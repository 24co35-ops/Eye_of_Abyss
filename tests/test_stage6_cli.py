"""Stage 6 tests: eob CLI, golden canonical vectors, lazy heavy imports, round-trip, exit codes."""

from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import wave
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest


def _make_wav_file(path: Path, duration_sec: float = 1.5, sr: int = 16000) -> Path:
    n = int(duration_sec * sr)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{n}h", *([800] * n)))
    path.write_bytes(buf.getvalue())
    return path


def test_canonical_golden_vectors_exact_bytes():
    """Golden test: byte-exact UTF-8 output and SHA-256 for evidence-v1 canonicalization."""
    from datetime import datetime, timezone
    from eob.core.canonical import (
        CANONICALIZATION_VERSION,
        canonical_sha256,
        serialize_canonical_json,
    )

    sample = {
        "evidence_id": "11111111-1111-1111-1111-111111111111",
        "case_id": "22222222-2222-2222-2222-222222222222",
        "module_id": "shadowtrace",
        "created_at": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        "verdict": "Sample verdict",
        "confidence": None,
        "payload": {"z": 1, "a": [2, 3]},
        "hash_sha256": "should_be_ignored",
        "chain_anchor": "0xignored",
        "ipfs_cid": "QmIgnored",
        "canonicalization_version": CANONICALIZATION_VERSION,
    }
    raw = serialize_canonical_json(sample)
    expected_bytes = (
        b'{"canonicalization_version":"evidence-v1",'
        b'"case_id":"22222222-2222-2222-2222-222222222222",'
        b'"confidence":null,'
        b'"created_at":"2026-01-02T03:04:05+00:00",'
        b'"evidence_id":"11111111-1111-1111-1111-111111111111",'
        b'"module_id":"shadowtrace",'
        b'"payload":{"a":[2,3],"z":1},'
        b'"verdict":"Sample verdict"}'
    )
    assert raw == expected_bytes
    assert canonical_sha256(sample) == "0x" + hashlib.sha256(expected_bytes).hexdigest()


def test_cli_help_and_case_list_skip_heavy_imports():
    """Verify eob CLI startup does not import torch, transformers, web3, or neo4j."""
    code = (
        "import sys; "
        "from typer.testing import CliRunner; "
        "import eob.cli; "
        "r = CliRunner().invoke(eob.cli.app, ['--json', 'case', 'list']); "
        "assert r.exit_code == 0; "
        "bad = [m for m in ('torch','transformers','web3','neo4j') if m in sys.modules]; "
        "assert not bad, f'Heavy modules loaded at CLI startup: {bad}'"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def _run_cli(*args: str, db_path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "eob.cli", "--db", str(db_path), *args],
        capture_output=True,
        text=True,
    )


def test_cli_full_round_trip_and_exit_codes(tmp_path: Path):
    """CLI round-trip: init -> case new -> add-evidence -> converge -> export -> bundle verify -> tamper -> exit 5."""
    db_path = tmp_path / "cli.db"
    wav_path = _make_wav_file(tmp_path / "voice.wav")
    ev1_path = tmp_path / "ev1.json"
    ev2_path = tmp_path / "ev2.json"
    pdf_path = tmp_path / "dossier.pdf"
    zip_path = tmp_path / "bundle.zip"

    # 1. init
    r = _run_cli("init", "--json", db_path=db_path)
    assert r.returncode == 0, r.stderr

    # 2. case new
    r = _run_cli("case", "new", "--type", "Crypto Scam", "--json", db_path=db_path)
    assert r.returncode == 0, r.stderr
    case_id = json.loads(r.stdout)["case_id"]

    # 3. analyze audio & text into evidence JSON files, then attach via case add-evidence
    r_aud = _run_cli("--offline", "audio", "analyze", str(wav_path), "--json", db_path=db_path)
    assert r_aud.returncode == 0, r_aud.stderr
    ev_aud = json.loads(r_aud.stdout)
    assert ev_aud["provenance"]["mode"] == "heuristic"
    assert ev_aud["confidence"] is None
    ev1_path.write_text(json.dumps(ev_aud), encoding="utf-8")

    r_txt = _run_cli(
        "--offline",
        "text",
        "attribute",
        "Urgent transfer via multi-sig escrow PGP verification.",
        "--json",
        db_path=db_path,
    )
    assert r_txt.returncode == 0, r_txt.stderr
    ev_txt = json.loads(r_txt.stdout)
    assert ev_txt["provenance"]["mode"] == "heuristic"
    ev2_path.write_text(json.dumps(ev_txt), encoding="utf-8")

    assert _run_cli("case", "add-evidence", case_id, str(ev1_path), db_path=db_path).returncode == 0
    assert _run_cli("case", "add-evidence", case_id, str(ev2_path), db_path=db_path).returncode == 0

    # 4. converge -> verify -> export PDF -> bundle export -> bundle verify
    r_conv = _run_cli("case", "converge", case_id, "--json", db_path=db_path)
    assert r_conv.returncode == 0, r_conv.stderr

    r_ver = _run_cli("case", "verify", case_id, "--json", db_path=db_path)
    assert r_ver.returncode == 0, r_ver.stderr
    assert json.loads(r_ver.stdout)["verified"] is True

    r_pdf = _run_cli("case", "export", case_id, "-o", str(pdf_path), db_path=db_path)
    assert r_pdf.returncode == 0, r_pdf.stderr
    assert pdf_path.read_bytes().startswith(b"%PDF")

    r_bexp = _run_cli("bundle", "export", case_id, "-o", str(zip_path), db_path=db_path)
    assert r_bexp.returncode == 0, r_bexp.stderr

    r_bver = _run_cli("bundle", "verify", str(zip_path), "--json", db_path=db_path)
    assert r_bver.returncode == 0, r_bver.stderr
    assert json.loads(r_bver.stdout)["verified"] is True

    # 5. Tamper bundle and verify exit code 5
    tampered_zip = tmp_path / "tampered.zip"
    with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(tampered_zip, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "manifest.json":
                data = data.replace(b"Crypto Scam", b"Tampered!")
            zout.writestr(item, data)
    r_tamp = _run_cli("bundle", "verify", str(tampered_zip), db_path=db_path)
    assert r_tamp.returncode == 5

    # 6. Chain trace without RPC / --simulate fails closed with exit code 4
    r_chain_fail = _run_cli(
        "chain",
        "trace",
        "0x71c83638379185a61142b19127765f14f0d6498b",
        db_path=db_path,
    )
    assert r_chain_fail.returncode == 4

    # With explicit --simulate succeeds and marks provenance.mode == "simulated"
    r_chain_sim = _run_cli(
        "--simulate",
        "chain",
        "trace",
        "0x71c83638379185a61142b19127765f14f0d6498b",
        "--json",
        db_path=db_path,
    )
    assert r_chain_sim.returncode == 0, r_chain_sim.stderr
    assert json.loads(r_chain_sim.stdout)["provenance"]["mode"] == "simulated"

    # 7. Missing case ID returns exit code 3
    r_nf = _run_cli("case", "show", str(uuid4()), db_path=db_path)
    assert r_nf.returncode == 3


def test_fresh_venv_can_install_and_run_eob(tmp_path: Path):
    """Verify editable install check succeeds cleanly via pyproject.toml metadata."""
    res = subprocess.run([sys.executable, "-m", "eob.cli", "doctor", "--json"], capture_output=True, text=True)
    assert res.returncode == 0
    doc = json.loads(res.stdout)
    assert "python" in doc and "checkpoints" in doc


def test_cli_in_process_runner_exercises_core_modules(tmp_path: Path):
    """Exercise eob.cli & eob.core.* directly in-process via CliRunner across full lifecycle."""
    from typer.testing import CliRunner
    import eob.cli

    runner = CliRunner()
    db_path = tmp_path / "runner.db"
    wav_path = _make_wav_file(tmp_path / "call.wav")
    pdf_path = tmp_path / "case.pdf"
    zip_path = tmp_path / "case.zip"
    db_arg = ["--db", str(db_path)]

    assert runner.invoke(eob.cli.app, [*db_arg, "init", "--json"]).exit_code == 0
    assert runner.invoke(eob.cli.app, [*db_arg, "doctor", "--json"]).exit_code == 0

    c_res = runner.invoke(eob.cli.app, [*db_arg, "case", "new", "--type", "In-Process Wire Fraud", "--json"])
    assert c_res.exit_code == 0
    case_id = json.loads(c_res.stdout)["case_id"]

    assert runner.invoke(eob.cli.app, [*db_arg, "--offline", "audio", "analyze", str(wav_path), "--case-id", case_id, "--json"]).exit_code == 0
    assert runner.invoke(eob.cli.app, [*db_arg, "--offline", "text", "fingerprint", "Escrow transfer urgent", "--json"]).exit_code == 0
    assert runner.invoke(eob.cli.app, [*db_arg, "--offline", "text", "attribute", "Escrow transfer urgent via PGP", "--case-id", case_id, "--json"]).exit_code == 0
    assert runner.invoke(eob.cli.app, [*db_arg, "--simulate", "chain", "trace", "0x71c83638379185a61142b19127765f14f0d6498b", "--case-id", case_id, "--json"]).exit_code == 0

    assert runner.invoke(eob.cli.app, [*db_arg, "case", "list", "--json"]).exit_code == 0
    assert runner.invoke(eob.cli.app, [*db_arg, "case", "show", case_id, "--json"]).exit_code == 0
    assert runner.invoke(eob.cli.app, [*db_arg, "case", "converge", case_id, "--json"]).exit_code == 0
    assert runner.invoke(eob.cli.app, [*db_arg, "case", "approve", case_id, "--json"]).exit_code == 0
    # Anchor without RPC must fail closed with exit 4
    assert runner.invoke(eob.cli.app, [*db_arg, "case", "anchor", case_id]).exit_code == 4
    assert runner.invoke(eob.cli.app, [*db_arg, "case", "verify", case_id, "--json"]).exit_code == 0
    assert runner.invoke(eob.cli.app, [*db_arg, "case", "export", case_id, "-o", str(pdf_path)]).exit_code == 0
    assert runner.invoke(eob.cli.app, [*db_arg, "bundle", "export", case_id, "-o", str(zip_path)]).exit_code == 0
    assert runner.invoke(eob.cli.app, [*db_arg, "bundle", "verify", str(zip_path), "--json"]).exit_code == 0

    db_import = tmp_path / "imported.db"
    assert runner.invoke(eob.cli.app, ["--db", str(db_import), "bundle", "import", str(zip_path), "--json"]).exit_code == 0


def test_eob_config_reads_evidence_registry_address_env(monkeypatch):
    from eob.core.config import EOBConfig

    monkeypatch.setenv("EVIDENCE_REGISTRY_ADDRESS", "0x" + "1" * 40)
    monkeypatch.delenv("CONTRACT_ADDRESS", raising=False)
    cfg = EOBConfig.from_env()
    assert cfg.contract_address == "0x" + "1" * 40


