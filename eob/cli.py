"""Eye of Abyss standalone Typer CLI.

Design constraint: never import heavy ML/blockchain frameworks (torch, transformers,
librosa, web3, neo4j, fastapi) at module load time so `eob --help` and metadata commands
complete in well under 1 second.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Literal

import typer

from eob.core.config import EOBConfig
from eob.core.errors import EXIT_INTERNAL, EXIT_OK, EOBError, NotFoundError
from eob.core.store import LocalCaseStore

app = typer.Typer(
    name="eob",
    help="Eye of Abyss cybercrime forensics CLI (honest provenance & canonical verification).",
    add_completion=False,
)
audio_app = typer.Typer(help="Voice deepfake screening (VoiceGuard).")
text_app = typer.Typer(help="Stylometric fingerprinting & actor attribution (ShadowTrace).")
chain_app = typer.Typer(help="Blockchain wallet tracing (ChainEye).")
case_app = typer.Typer(help="Local case ledger & anchoring lifecycle.")
bundle_app = typer.Typer(help="Signed/checksummed forensic ZIP bundles.")

app.add_typer(audio_app, name="audio")
app.add_typer(text_app, name="text")
app.add_typer(chain_app, name="chain")
app.add_typer(case_app, name="case")
app.add_typer(bundle_app, name="bundle")


class _CLIState:
    def __init__(self) -> None:
        self.json_out: bool = False
        self.quiet: bool = False
        self.seed: int | None = None
        self.offline: bool = False
        self.simulate: bool = False
        self.device: str = "auto"
        self.cache_dir: Path | None = None
        self.no_cache: bool = False
        self.db_path: Path | None = None

    def config(self) -> EOBConfig:
        return EOBConfig.from_env(
            db_path=self.db_path,
            cache_dir=self.cache_dir,
            no_cache=self.no_cache,
            offline=self.offline,
            simulate=self.simulate,
            device=self.device,
            seed=self.seed,
        )

    def store(self) -> LocalCaseStore:
        return LocalCaseStore(self.config().db_path)


def _state(ctx: typer.Context) -> _CLIState:
    if isinstance(ctx.obj, _CLIState):
        return ctx.obj
    st = _CLIState()
    ctx.obj = st
    return st


def _apply_overrides(
    st: _CLIState,
    *,
    json_out: bool = False,
    quiet: bool = False,
    offline: bool = False,
    simulate: bool = False,
    seed: int | None = None,
    device: str | None = None,
    cache_dir: Path | None = None,
    no_cache: bool = False,
    db_path: Path | None = None,
) -> None:
    if json_out:
        st.json_out = True
    if quiet:
        st.quiet = True
    if offline:
        st.offline = True
    if simulate:
        st.simulate = True
    if seed is not None:
        st.seed = seed
    if device is not None:
        st.device = device
    if cache_dir is not None:
        st.cache_dir = cache_dir
    if no_cache:
        st.no_cache = True
    if db_path is not None:
        st.db_path = db_path


def _emit(payload: object, st: _CLIState, summary: str | None = None) -> None:
    if st.json_out:
        typer.echo(json.dumps(payload, indent=2, default=str))
    elif not st.quiet:
        typer.echo(summary if summary is not None else json.dumps(payload, indent=2, default=str))


def _handle_error(exc: Exception) -> None:
    if isinstance(exc, EOBError):
        typer.echo(f"Error [{exc.exit_code}]: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code)
    typer.echo(f"Internal error: {exc}", err=True)
    raise typer.Exit(code=EXIT_INTERNAL)


@app.callback()
def _root_callback(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress non-JSON text output"),
    seed: int | None = typer.Option(None, "--seed", help="Optional deterministic seed"),
    offline: bool = typer.Option(False, "--offline", help="Disallow network/RPC calls"),
    simulate: bool = typer.Option(False, "--simulate", help="Explicitly allow simulated provider outputs"),
    device: str = typer.Option("auto", "--device", help="Execution device (auto|cpu|cuda)"),
    cache_dir: Path | None = typer.Option(None, "--cache-dir", help="Cache directory override"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Disable local cache directory"),
    db_path: Path | None = typer.Option(None, "--db", help="Local SQLite database path"),
) -> None:
    st = _state(ctx)
    _apply_overrides(
        st,
        json_out=json_output,
        quiet=quiet,
        seed=seed,
        offline=offline,
        simulate=simulate,
        device=device,
        cache_dir=cache_dir,
        no_cache=no_cache,
        db_path=db_path,
    )


@app.command()
def doctor(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Inspect runtime environment, checkpoints, and optional provider configuration."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    cfg = st.config()

    packages = ["typer", "pydantic", "cryptography", "httpx", "torch", "librosa", "web3", "reportlab", "uvicorn"]
    pkg_status = {name: (importlib.util.find_spec(name) is not None) for name in packages}

    checkpoints = {
        "VOICEGUARD_SPOOF_MODEL": os.getenv("VOICEGUARD_SPOOF_MODEL", "").strip() or None,
        "VOICEGUARD_ECAPA_WEIGHTS": os.getenv("VOICEGUARD_ECAPA_WEIGHTS", "").strip() or None,
        "CHAIN_EYE_GNN_WEIGHTS": os.getenv("CHAIN_EYE_GNN_WEIGHTS", "").strip() or None,
    }
    report = {
        "python": sys.version.split()[0],
        "db_path": str(cfg.db_path),
        "db_exists": cfg.db_path.exists(),
        "offline": cfg.offline,
        "rpc_configured": bool(cfg.chain_rpc_url and cfg.contract_address),
        "evm_explorer_configured": bool(cfg.alchemy_api_key or cfg.etherscan_api_key),
        "packages": pkg_status,
        "checkpoints": checkpoints,
    }
    _emit(report, st, summary=f"EOB doctor: python={report['python']} db={report['db_path']} rpc={report['rpc_configured']}")


@app.command()
def init(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Initialize local case database and workspace directories."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    cfg = st.config()
    store = LocalCaseStore(cfg.db_path)
    store.init_schema()
    if cfg.cache_dir is not None:
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    _emit(
        {"status": "initialized", "db_path": str(cfg.db_path)},
        st,
        summary=f"Initialized EOB database at {cfg.db_path}",
    )


# ── Audio commands ────────────────────────────────────────────────────────────

@audio_app.command("analyze")
def audio_analyze(
    ctx: typer.Context,
    audio_path: Path = typer.Argument(..., help="Audio file path (WAV/MP3/FLAC/M4A)"),
    case_id: str | None = typer.Option(None, "--case-id", help="Attach output evidence to existing case"),
    model: Literal["ensemble", "distilwav2vec2", "ecapa_tdnn", "heuristic"] = typer.Option("ensemble", "--model"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Run VoiceGuard analysis on an audio recording."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.audio import analyze

        ev = analyze(audio_path, st.config(), case_id=case_id, model_choice=model)
        if case_id:
            st.store().add_evidence(case_id, ev)
        _emit(ev, st, summary=f"[{ev['provenance']['mode']}] {ev['verdict']} ({ev['hash_sha256']})")
    except Exception as exc:
        _handle_error(exc)


# ── Text commands ─────────────────────────────────────────────────────────────

def _read_text_input(text_or_path: str) -> str:
    p = Path(text_or_path)
    if p.is_file():
        return p.read_text(encoding="utf-8")
    return text_or_path


@text_app.command("fingerprint")
def text_fingerprint(
    ctx: typer.Context,
    text_or_path: str = typer.Argument(..., help="Text string or path to UTF-8 text file"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Extract stylometric feature vector (653 dims) from text."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.text import fingerprint

        res = fingerprint(_read_text_input(text_or_path), st.config())
        _emit(res, st, summary=f"Fingerprint dim={res['vector_dim']} spec={res['vector_spec']}")
    except Exception as exc:
        _handle_error(exc)


@text_app.command("attribute")
def text_attribute(
    ctx: typer.Context,
    text_or_path: str = typer.Argument(..., help="Text string or path to UTF-8 text file"),
    case_id: str | None = typer.Option(None, "--case-id"),
    k: int = typer.Option(5, "--k"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Run ShadowTrace attribution and output EvidenceObject."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.text import attribute

        ev = attribute(_read_text_input(text_or_path), st.config(), case_id=case_id, k=k)
        if case_id:
            st.store().add_evidence(case_id, ev)
        _emit(ev, st, summary=f"[{ev['provenance']['mode']}] {ev['verdict']} ({ev['hash_sha256']})")
    except Exception as exc:
        _handle_error(exc)


# ── Chain commands ────────────────────────────────────────────────────────────

@chain_app.command("trace")
def chain_trace(
    ctx: typer.Context,
    wallet_address: str = typer.Argument(..., help="Cryptocurrency wallet address"),
    case_id: str | None = typer.Option(None, "--case-id"),
    chain: Literal["auto", "bitcoin", "ethereum", "polygon"] = typer.Option("auto", "--chain"),
    depth: int = typer.Option(3, "--depth"),
    simulate: bool = typer.Option(False, "--simulate", help="Explicitly allow simulated trace fallback"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Trace wallet hops; fails closed (exit 4) when live provider unavailable unless --simulate."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output, simulate=simulate)
    try:
        from eob.core.chain import trace

        ev = trace(wallet_address, st.config(), case_id=case_id, chain=chain, depth=depth)
        if case_id:
            st.store().add_evidence(case_id, ev)
        _emit(ev, st, summary=f"[{ev['provenance']['mode']}] {ev['verdict']} ({ev['hash_sha256']})")
    except Exception as exc:
        _handle_error(exc)


# ── Case commands ─────────────────────────────────────────────────────────────

@case_app.command("new")
def case_new(
    ctx: typer.Context,
    complainant_type: str = typer.Option("cli_investigation", "--type"),
    reported_loss: str | None = typer.Option(None, "--loss"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Create a new local investigation case."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.case import new_case

        c = new_case(st.store(), st.config(), complainant_type=complainant_type, reported_loss=reported_loss)
        _emit(c, st, summary=f"Created case {c['case_id']} (status={c['status']})")
    except Exception as exc:
        _handle_error(exc)


@case_app.command("list")
def case_list(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """List local investigation cases."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.case import list_cases

        items = list_cases(st.store())
        lines = "\n".join(f"{c['case_id']}  {c['status']}  evidence={c['evidence_count']}  {c['complainant_type']}" for c in items)
        _emit(items, st, summary=lines or "No cases found.")
    except Exception as exc:
        _handle_error(exc)


@case_app.command("show")
def case_show(
    ctx: typer.Context,
    case_id: str = typer.Argument(...),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Inspect a case and its evidence provenance."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.case import show_case

        c = show_case(st.store(), case_id)
        summary = f"Case {c['case_id']} status={c['status']} evidence={c['evidence_count']}"
        _emit(c, st, summary=summary)
    except Exception as exc:
        _handle_error(exc)


@case_app.command("add-evidence")
def case_add_evidence(
    ctx: typer.Context,
    case_id: str = typer.Argument(...),
    evidence_json: Path = typer.Argument(..., help="Path to EvidenceObject JSON file"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Attach an EvidenceObject JSON file to a local case."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.case import add_evidence

        if not evidence_json.is_file():
            raise NotFoundError(f"Evidence JSON not found: {evidence_json}")
        data = json.loads(evidence_json.read_text(encoding="utf-8"))
        saved = add_evidence(st.store(), case_id, data)
        _emit(saved, st, summary=f"Added {saved['evidence_id']} ({saved['module_id']}) hash={saved['hash_sha256']}")
    except Exception as exc:
        _handle_error(exc)


@case_app.command("converge")
def case_converge(
    ctx: typer.Context,
    case_id: str = typer.Argument(...),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Compute cross-module convergence signals on case evidence."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.case import converge_case

        updated = converge_case(st.store(), case_id, st.config())
        _emit(updated, st, summary=f"Converged case {case_id}: {updated['convergence']}")
    except Exception as exc:
        _handle_error(exc)


@case_app.command("approve")
def case_approve(
    ctx: typer.Context,
    case_id: str = typer.Argument(...),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Approve case for anchoring (READY_TO_ANCHOR)."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.case import approve_case

        updated = approve_case(st.store(), case_id, st.config())
        _emit(updated, st, summary=f"Case {case_id} status={updated['status']}")
    except Exception as exc:
        _handle_error(exc)


@case_app.command("anchor")
def case_anchor(
    ctx: typer.Context,
    case_id: str = typer.Argument(...),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Anchor unanchored evidence onto EvidenceRegistry; fails closed without RPC/key."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.case import anchor_case

        updated = anchor_case(st.store(), case_id, st.config())
        _emit(updated, st, summary=f"Case {case_id} anchored tx={updated['anchor_tx_hashes']}")
    except Exception as exc:
        _handle_error(exc)


@case_app.command("verify")
def case_verify(
    ctx: typer.Context,
    case_id: str = typer.Argument(...),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Recompute canonical hashes and verify any on-chain anchors."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.case import verify_case

        report = verify_case(st.store(), case_id, st.config())
        _emit(report, st, summary=f"Verified case {case_id}: {report['evidence_count']} items OK")
    except Exception as exc:
        _handle_error(exc)


@case_app.command("export")
def case_export_pdf(
    ctx: typer.Context,
    case_id: str = typer.Argument(...),
    output: Path = typer.Option(..., "--output", "-o", help="Output PDF path"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Render case PDF dossier."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.case import export_case_pdf

        out = export_case_pdf(st.store(), case_id, output)
        _emit({"case_id": case_id, "pdf_path": str(out)}, st, summary=f"Exported PDF -> {out}")
    except Exception as exc:
        _handle_error(exc)


# ── Bundle commands ───────────────────────────────────────────────────────────

@bundle_app.command("export")
def bundle_export(
    ctx: typer.Context,
    case_id: str = typer.Argument(...),
    output: Path = typer.Option(..., "--output", "-o", help="Output ZIP path"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Export case and evidence ledger as a verified ZIP bundle."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.bundle import export_bundle

        out = export_bundle(st.store(), case_id, output)
        _emit({"case_id": case_id, "bundle_path": str(out)}, st, summary=f"Exported bundle -> {out}")
    except Exception as exc:
        _handle_error(exc)


@bundle_app.command("import")
def bundle_import(
    ctx: typer.Context,
    bundle_path: Path = typer.Argument(...),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Verify and import a case ZIP bundle as an unverified draft."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.bundle import import_bundle

        imported = import_bundle(st.store(), bundle_path, st.config())
        _emit(imported, st, summary=f"Imported case {imported['case_id']} as CREATED draft")
    except Exception as exc:
        _handle_error(exc)


@bundle_app.command("verify")
def bundle_verify(
    ctx: typer.Context,
    bundle_path: Path = typer.Argument(...),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Verify ZIP checksums, paths, and canonical SHA-256 of all manifest evidence."""
    st = _state(ctx)
    _apply_overrides(st, json_out=json_output)
    try:
        from eob.core.bundle import verify_bundle

        report = verify_bundle(bundle_path)
        _emit(report, st, summary=f"Bundle verified: {report['evidence_count']} evidence items intact")
    except Exception as exc:
        _handle_error(exc)


# ── Serve command ─────────────────────────────────────────────────────────────

@app.command()
def serve(
    service: Literal["case-engine", "voiceguard", "shadowtrace", "chaineye"] = typer.Option(
        "case-engine", "--service"
    ),
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int | None = typer.Option(None, "--port"),
) -> None:
    """Run one of the FastAPI microservices via uvicorn."""
    mapping = {
        "case-engine": ("services.case_engine.main:app", 8000),
        "voiceguard": ("services.voiceguard.main:app", 8001),
        "shadowtrace": ("services.shadowtrace.main:app", 8002),
        "chaineye": ("services.chaineye.main:app", 8003),
    }
    target, default_port = mapping[service]
    import uvicorn

    uvicorn.run(target, host=host, port=port or default_port, reload=False)


def main() -> int:
    app()
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())

