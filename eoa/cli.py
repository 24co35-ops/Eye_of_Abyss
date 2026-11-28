"""Standalone CLI entrypoint (`eoa <command>`) for Eye of Abyss."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional, Sequence
from uuid import UUID, uuid4

from eoa.anchoring import HardenedAnchorClient
from eoa.core.interfaces import AnalysisError, ModuleInput
from eoa.core.logging import bind_case_id, get_case_logger
from eoa.modules import get_module, list_available_modules
from eoa.orchestrator import AsyncTaskRunner
from eoa.storage import SQLStorageBackend, get_storage_backend
from shared.case_transfer import export_case_package

logger = get_case_logger("eoa.cli")


class AnchoredConfigError(ValueError):
    """Raised when --mode anchored is selected without required RPC/wallet config."""


def validate_anchored_config(
    network: Optional[str] = None,
    rpc_url: Optional[str] = None,
    private_key: Optional[str] = None,
    contract_address: Optional[str] = None,
) -> dict[str, str]:
    """Fail fast if --mode anchored is requested without RPC URL, wallet key, and contract address."""
    net = (network or os.getenv("BLOCKCHAIN_NETWORK", "polygon")).strip().lower()

    rpc_env_candidates = {
        "polygon": ("POLYGON_RPC_URL", "BLOCKCHAIN_RPC_URL"),
        "amoy": ("POLYGON_RPC_URL", "BLOCKCHAIN_RPC_URL"),
        "mumbai": ("POLYGON_RPC_URL", "BLOCKCHAIN_RPC_URL"),
        "ethereum": ("ETH_RPC_URL", "BLOCKCHAIN_RPC_URL"),
        "sepolia": ("ETH_RPC_URL", "BLOCKCHAIN_RPC_URL"),
        "arbitrum": ("ARBITRUM_RPC_URL", "BLOCKCHAIN_RPC_URL"),
    }.get(net, ("BLOCKCHAIN_RPC_URL", "POLYGON_RPC_URL"))

    resolved_rpc = (rpc_url or "").strip()
    if not resolved_rpc:
        for env_name in rpc_env_candidates:
            val = os.getenv(env_name, "").strip()
            if val:
                resolved_rpc = val
                break

    resolved_pk = (private_key or os.getenv("PRIVATE_KEY", "")).strip()
    resolved_contract = (contract_address or os.getenv("EVIDENCE_REGISTRY_ADDRESS", "")).strip()

    missing: list[str] = []
    if not resolved_rpc:
        missing.append(f"RPC_URL ({' or '.join(rpc_env_candidates)})")
    if not resolved_pk:
        missing.append("PRIVATE_KEY (wallet private key)")
    if not resolved_contract:
        missing.append("EVIDENCE_REGISTRY_ADDRESS (deployed EvidenceRegistry contract address)")

    if missing:
        raise AnchoredConfigError(
            "Anchored mode (--mode anchored) requires valid blockchain configuration before execution. "
            f"Missing: {', '.join(missing)}. Use '--mode local' to run locally without anchoring."
        )

    cleaned_pk = resolved_pk.removeprefix("0x")
    if len(cleaned_pk) != 64:
        raise AnchoredConfigError(
            "Anchored mode (--mode anchored) failed fast: PRIVATE_KEY must be a 32-byte (64 hex chars) EVM key."
        )
    try:
        bytes.fromhex(cleaned_pk)
    except ValueError as exc:
        raise AnchoredConfigError(
            "Anchored mode (--mode anchored) failed fast: PRIVATE_KEY contains non-hex characters."
        ) from exc

    return {
        "network": net,
        "rpc_url": resolved_rpc,
        "private_key": resolved_pk,
        "contract_address": resolved_contract,
    }


def _select_modules_for_input(args: argparse.Namespace) -> list[str]:
    selected: list[str] = []
    if getattr(args, "audio", None):
        selected.append("voiceguard")
    if getattr(args, "text", None) or getattr(args, "text_file", None):
        selected.append("shadowtrace")
    if getattr(args, "wallet", None) or getattr(args, "tx", None):
        selected.append("chaineye")
    return selected


def _build_module_input(args: argparse.Namespace, case_id: UUID) -> ModuleInput:
    text_sample: Optional[str] = getattr(args, "text", None)
    text_file = getattr(args, "text_file", None)
    if text_file:
        text_path = Path(text_file)
        if not text_path.exists():
            raise FileNotFoundError(f"Text file not found: {text_file}")
        text_sample = text_path.read_text(encoding="utf-8")

    return ModuleInput(
        case_id=case_id,
        officer_id=getattr(args, "officer", "OFFICER_CLI"),
        audio_path=getattr(args, "audio", None),
        voice_model=getattr(args, "voice_model", "ensemble"),
        text_sample=text_sample,
        handle=getattr(args, "handle", None),
        wallet_address=getattr(args, "wallet", None),
        tx_hash=getattr(args, "tx", None),
        chain=getattr(args, "chain", "auto"),
        depth=getattr(args, "depth", 3),
    )


def _parse_module_timeouts(raw_items: Optional[list[str]]) -> dict[str, float]:
    parsed: dict[str, float] = {}
    for item in raw_items or []:
        if "=" not in item:
            continue
        mod, val = item.split("=", 1)
        parsed[mod.strip().lower()] = float(val.strip())
    return parsed


async def _run_analyze(args: argparse.Namespace) -> int:
    mode: str = args.mode
    if mode == "anchored":
        try:
            anchor_cfg = validate_anchored_config(
                network=getattr(args, "network", None),
                rpc_url=getattr(args, "rpc_url", None),
            )
        except AnchoredConfigError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 2
    else:
        anchor_cfg = None

    modules_to_run = _select_modules_for_input(args)
    if not modules_to_run:
        print(
            "[ERROR] No forensic inputs provided. Supply at least one of: --audio, --text/--text-file, --wallet, or --tx.",
            file=sys.stderr,
        )
        return 2

    case_uuid = UUID(args.case_id) if args.case_id else uuid4()
    module_input = _build_module_input(args, case_uuid)
    backend: SQLStorageBackend = get_storage_backend(db_url=getattr(args, "db_url", None))
    runner = AsyncTaskRunner(
        default_timeout=getattr(args, "timeout", 30.0),
        module_timeouts=_parse_module_timeouts(getattr(args, "module_timeout", None)),
    )

    try:
        with bind_case_id(case_uuid):
            orch = await runner.run(
                modules_to_run,
                module_input,
                backend=backend,
                mode=mode,
                idempotency_prefix=getattr(args, "idempotency_key", None),
            )

            results: list[dict[str, Any]] = []
            failures: list[dict[str, Any]] = []

            anchor_client: Optional[HardenedAnchorClient] = None
            if mode == "anchored" and anchor_cfg is not None:
                anchor_client = HardenedAnchorClient(
                    backend=backend,
                    rpc_url=anchor_cfg["rpc_url"],
                    private_key=anchor_cfg["private_key"],
                    contract_address=anchor_cfg["contract_address"],
                    network=anchor_cfg["network"],
                )

            for outcome in orch.succeeded:
                persisted = outcome.evidence
                assert persisted is not None
                entry: dict[str, Any] = {
                    "module_id": outcome.module_id,
                    "evidence_id": str(persisted.evidence_id),
                    "verdict_code": persisted.verdict_code,
                    "verdict": persisted.verdict,
                    "confidence": persisted.confidence,
                    "confidence_tier": persisted.confidence_tier,
                    "hash_sha256": persisted.hash_sha256,
                    "duration_ms": outcome.duration_ms,
                    "deduplicated": outcome.deduplicated,
                }
                if anchor_client is not None:
                    anchor_out = await anchor_client.anchor_evidence(
                        persisted.model_dump(mode="json"),
                    )
                    entry["anchor_status"] = anchor_out.status
                    if anchor_out.tx_hash:
                        entry["tx_hash"] = anchor_out.tx_hash
                        entry["ipfs_cid"] = anchor_out.ipfs_cid
                    if anchor_out.error:
                        failures.append(
                            {
                                "module_id": outcome.module_id,
                                "status": anchor_out.status,
                                "duration_ms": outcome.duration_ms,
                                "error": anchor_out.error,
                            }
                        )
                results.append(entry)

            for outcome in orch.failed:
                failures.append(
                    {
                        "module_id": outcome.module_id,
                        "status": outcome.status,
                        "duration_ms": outcome.duration_ms,
                        "error": outcome.error or "unknown failure",
                    }
                )

            anchoring_status = (
                "skipped (local mode — blockchain anchoring and IPFS pinning disabled)"
                if mode == "local"
                else f"anchored on {anchor_cfg['network']}"  # type: ignore[index]
            )

            output = {
                "case_id": str(case_uuid),
                "status": orch.status,
                "incomplete": orch.incomplete,
                "mode": mode,
                "anchoring": anchoring_status,
                "convergence": orch.convergence,
                "results": results,
                "failures": failures,
            }

            if args.json:
                print(json.dumps(output, indent=2))
            else:
                print(f"Case ID   : {case_uuid}")
                print(f"Status    : {orch.status}{' (INCOMPLETE)' if orch.incomplete else ''}")
                print(f"Mode      : {mode}")
                print(f"Anchoring : {anchoring_status}")
                for r in results:
                    dedup_tag = " [idempotent replay]" if r.get("deduplicated") else ""
                    print(
                        f"  [{r['module_id']}] {r['verdict_code']} ({r['confidence']*100:.1f}% {r['confidence_tier']}) [{r['duration_ms']}ms]{dedup_tag}"
                    )
                    print(f"    Verdict : {r['verdict']}")
                    print(f"    SHA-256 : {r['hash_sha256']}")
                    if r.get("tx_hash"):
                        print(f"    TX Hash : {r['tx_hash']} (IPFS: {r.get('ipfs_cid')})")
                if orch.convergence:
                    print(f"  [convergence] confidence={orch.convergence.get('convergence_confidence')}")
                for f in failures:
                    print(
                        f"  [{f['module_id']}] {f['status']} ({f['duration_ms']}ms): {f['error']}",
                        file=sys.stderr,
                    )

            return 0 if not failures else 1
    finally:
        await backend.close()


async def _run_case_list(args: argparse.Namespace) -> int:
    backend = get_storage_backend(db_url=getattr(args, "db_url", None))
    try:
        cases = await backend.list_cases(limit=args.limit)
        if args.json:
            print(
                json.dumps(
                    [c.model_dump(mode="json") for c in cases],
                    indent=2,
                )
            )
        else:
            if not cases:
                print("No cases found in local store.")
                return 0
            for c in cases:
                print(
                    f"{c.case_id} | {c.status:<20} | evidence={len(c.evidence)} | updated={c.updated_at.isoformat()}"
                )
        return 0
    finally:
        await backend.close()


async def _run_case_show(args: argparse.Namespace) -> int:
    backend = get_storage_backend(db_url=getattr(args, "db_url", None))
    try:
        case = await backend.get_case(args.case_id)
        if case is None:
            print(f"[ERROR] Case not found: {args.case_id}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(case.model_dump(mode="json"), indent=2))
        else:
            print(f"Case ID   : {case.case_id}")
            print(f"Status    : {case.status}")
            print(f"Created   : {case.created_at.isoformat()} by {case.created_by}")
            print(f"Modules   : {', '.join(case.modules_assigned) or 'none'}")
            print(f"Evidence  : {len(case.evidence)} item(s)")
            for ev in case.evidence:
                anchor = ev.chain_anchor or "unanchored (local)"
                print(
                    f"  - [{ev.module_id}] {ev.verdict_code} ({ev.confidence*100:.1f}%) sha256={ev.hash_sha256[:18]}... anchor={anchor}"
                )
        return 0
    finally:
        await backend.close()


async def _run_case_export(args: argparse.Namespace) -> int:
    backend = get_storage_backend(db_url=getattr(args, "db_url", None))
    try:
        case = await backend.get_case(args.case_id)
        if case is None:
            print(f"[ERROR] Case not found: {args.case_id}", file=sys.stderr)
            return 1
        case_dict = {
            "case_id": str(case.case_id),
            "status": case.status,
            "created_at": case.created_at.isoformat(),
            "updated_at": case.updated_at.isoformat(),
            "created_by": case.created_by,
            "complainant_type": case.complainant_type,
            "reported_loss": case.reported_loss,
            "modules_assigned": case.modules_assigned,
            "convergence": case.convergence.model_dump(mode="json") if case.convergence else None,
            "anchor_tx_hashes": case.anchor_tx_hashes,
        }
        ev_list = [e.model_dump(mode="json") for e in case.evidence]
        zip_bytes = export_case_package(case_dict, ev_list)

        out_path = Path(args.output or f"eob_case_{str(case.case_id)[:8]}.zip")
        out_path.write_bytes(zip_bytes)
        print(f"Exported case package to {out_path.resolve()} ({len(zip_bytes)} bytes)")
        return 0
    finally:
        await backend.close()


async def _run_anchor_case(args: argparse.Namespace) -> int:
    mode: str = args.mode
    if mode == "local":
        print("Anchoring skipped (local mode — use '--mode anchored' to pin to IPFS and submit EVM tx).")
        return 0

    try:
        anchor_cfg = validate_anchored_config(
            network=getattr(args, "network", None),
            rpc_url=getattr(args, "rpc_url", None),
        )
    except AnchoredConfigError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    backend = get_storage_backend(db_url=getattr(args, "db_url", None))
    try:
        client = HardenedAnchorClient(
            backend=backend,
            rpc_url=anchor_cfg["rpc_url"],
            private_key=anchor_cfg["private_key"],
            contract_address=anchor_cfg["contract_address"],
            network=anchor_cfg["network"],
            max_retries=getattr(args, "max_retries", 3),
        )

        if args.target == "retry":
            try:
                outcomes = await client.retry_dead_letters(
                    target_id=getattr(args, "retry_id", None),
                    retry_all=bool(getattr(args, "all", False) or not getattr(args, "retry_id", None)),
                )
            except ValueError as exc:
                print(f"[ERROR] {exc}", file=sys.stderr)
                return 2

            serialized = [
                {
                    "idempotency_key": o.idempotency_key,
                    "evidence_id": o.evidence_id,
                    "case_id": o.case_id,
                    "status": o.status,
                    "tx_hash": o.tx_hash,
                    "error": o.error,
                }
                for o in outcomes
            ]
            if args.json:
                print(json.dumps({"retried": serialized}, indent=2))
            else:
                if not outcomes:
                    print("Dead-letter queue is empty; nothing to retry.")
                for o in outcomes:
                    detail = f"tx={o.tx_hash}" if o.tx_hash else f"error={o.error}"
                    print(f"  [{o.status}] {o.idempotency_key} -> {detail}")
            return 0 if all(o.status == "CONFIRMED" for o in outcomes) else 1

        case = await backend.get_case(args.target)
        if case is None:
            print(f"[ERROR] Case not found: {args.target}", file=sys.stderr)
            return 1

        anchored: list[dict[str, Any]] = []
        any_failed = False
        for ev in case.evidence:
            out = await client.anchor_evidence(ev.model_dump(mode="json"))
            if out.status != "CONFIRMED":
                any_failed = True
            anchored.append(
                {
                    "evidence_id": str(ev.evidence_id),
                    "idempotency_key": out.idempotency_key,
                    "status": out.status,
                    "tx_hash": out.tx_hash,
                    "ipfs_cid": out.ipfs_cid,
                    "deduplicated": out.deduplicated,
                    "error": out.error,
                }
            )

        if args.json:
            print(json.dumps({"case_id": str(case.case_id), "anchored": anchored}, indent=2))
        else:
            print(f"Processed {len(anchored)} evidence item(s) for case {case.case_id}")
            for item in anchored:
                status_note = f"tx={item['tx_hash']}" if item["tx_hash"] else f"DEAD_LETTER ({item['error']})"
                print(f"  - {item['evidence_id']} [{item['status']}] -> {status_note}")
        return 1 if any_failed else 0
    finally:
        await backend.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eoa",
        description="Eye of Abyss — Standalone Multi-Modal Cybercrime Forensic CLI",
    )
    parser.add_argument("--db-url", help="Override SQLAlchemy database URL (defaults to ~/.eob/eoa.db)")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # eoa modules
    p_mod = subparsers.add_parser("modules", help="List available in-process forensic modules")
    p_mod.add_argument("--json", action="store_true", help="Emit JSON output")

    # eoa analyze
    p_an = subparsers.add_parser("analyze", help="Analyze forensic evidence in-process")
    p_an.add_argument("--audio", help="Path to audio recording (.wav/.mp3/.flac) for VoiceGuard")
    p_an.add_argument("--voice-model", default="ensemble", choices=["ensemble", "distilwav2vec2", "ecapa_tdnn", "heuristic"])
    p_an.add_argument("--text", help="Text sample for ShadowTrace stylometry")
    p_an.add_argument("--text-file", help="Path to text file for ShadowTrace stylometry")
    p_an.add_argument("--handle", help="Suspect alias/handle metadata")
    p_an.add_argument("--wallet", help="Cryptocurrency wallet address for ChainEye")
    p_an.add_argument("--tx", help="Transaction hash for ChainEye")
    p_an.add_argument("--chain", default="auto", help="Blockchain network (auto, bitcoin, ethereum, polygon)")
    p_an.add_argument("--depth", type=int, default=3, help="Transaction graph trace depth")
    p_an.add_argument("--case-id", help="Existing or explicit Case UUID")
    p_an.add_argument("--officer", default="OFFICER_CLI", help="Submitting officer identifier")
    p_an.add_argument("--idempotency-key", help="Client idempotency key for deduplicated submissions")
    p_an.add_argument(
        "--mode",
        choices=["local", "anchored"],
        default="local",
        help="Execution mode: 'local' skips IPFS/blockchain anchoring; 'anchored' requires RPC + wallet upfront",
    )
    p_an.add_argument("--network", help="Target EVM network for anchored mode")
    p_an.add_argument("--rpc-url", help="Override EVM RPC URL for anchored mode")
    p_an.add_argument("--timeout", type=float, default=30.0, help="Per-module execution timeout in seconds (default: 30)")
    p_an.add_argument(
        "--module-timeout",
        action="append",
        help="Override timeout for a single module (e.g. --module-timeout shadowtrace=5)",
    )
    p_an.add_argument("--json", action="store_true", help="Emit structured JSON output")

    # eoa case ...
    p_case = subparsers.add_parser("case", help="Inspect and export persisted investigation cases")
    case_sub = p_case.add_subparsers(dest="case_action", required=True)

    p_clist = case_sub.add_parser("list", help="List persisted cases")
    p_clist.add_argument("--limit", type=int, default=50)
    p_clist.add_argument("--json", action="store_true")

    p_cshow = case_sub.add_parser("show", help="Show case details and evidence")
    p_cshow.add_argument("case_id", help="Case UUID")
    p_cshow.add_argument("--json", action="store_true")

    p_cexp = case_sub.add_parser("export", help="Export verifiable case evidence ZIP package")
    p_cexp.add_argument("case_id", help="Case UUID")
    p_cexp.add_argument("--output", "-o", help="Output zip path")

    # eoa anchor ...
    p_anc = subparsers.add_parser("anchor", help="Anchor a persisted case or retry dead-letter anchors")
    p_anc.add_argument("target", help="Case UUID to anchor, or 'retry' to replay dead_letter.jsonl")
    p_anc.add_argument("--all", action="store_true", help="With 'retry': replay all dead-letter anchors")
    p_anc.add_argument("--id", dest="retry_id", help="With 'retry': specific idempotency key, evidence_id, or case_id")
    p_anc.add_argument("--max-retries", type=int, default=3, help="Max EVM RPC attempts per anchor (default: 3)")
    p_anc.add_argument("--mode", choices=["local", "anchored"], default="anchored")
    p_anc.add_argument("--network", help="EVM network name (e.g. polygon, ethereum, arbitrum)")
    p_anc.add_argument("--rpc-url", help="Override EVM RPC URL")
    p_anc.add_argument("--json", action="store_true")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "modules":
        mods = [{"module_id": m, "description": get_module(m).description} for m in list_available_modules()]
        if args.json:
            print(json.dumps(mods, indent=2))
        else:
            for m in mods:
                print(f"{m['module_id']:<14} - {m['description']}")
        return 0

    if args.command == "analyze":
        return asyncio.run(_run_analyze(args))

    if args.command == "case":
        if args.case_action == "list":
            return asyncio.run(_run_case_list(args))
        if args.case_action == "show":
            return asyncio.run(_run_case_show(args))
        if args.case_action == "export":
            return asyncio.run(_run_case_export(args))

    if args.command == "anchor":
        return asyncio.run(_run_anchor_case(args))

    parser.print_help()
    return 1
