"""Unit tests for EOA standalone CLI entrypoint and mode validation (PR 3)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eoa.cli import AnchoredConfigError, main, validate_anchored_config


@pytest.fixture
def isolated_cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("EOA_HOME", str(tmp_path))
    for var in (
        "DATABASE_URL",
        "EOA_DATABASE_URL",
        "POLYGON_RPC_URL",
        "BLOCKCHAIN_RPC_URL",
        "ETH_RPC_URL",
        "ARBITRUM_RPC_URL",
        "PRIVATE_KEY",
        "EVIDENCE_REGISTRY_ADDRESS",
    ):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def test_anchored_mode_fails_fast_without_config(isolated_cli_env: Path, capsys):
    """Verify --mode anchored aborts immediately with exit code 2 when RPC/wallet missing."""
    exit_code = main(["analyze", "--text", "sample scam message", "--mode", "anchored"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "Anchored mode (--mode anchored) requires valid blockchain configuration" in captured.err
    assert "RPC_URL" in captured.err
    assert "PRIVATE_KEY" in captured.err
    assert "EVIDENCE_REGISTRY_ADDRESS" in captured.err


def test_validate_anchored_config_rejects_bad_key(isolated_cli_env: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POLYGON_RPC_URL", "https://rpc-amoy.polygon.technology/")
    monkeypatch.setenv("PRIVATE_KEY", "not-a-valid-key")
    monkeypatch.setenv("EVIDENCE_REGISTRY_ADDRESS", "0x89F2A93C72E34159042b781E6B8c4D1194209581")

    with pytest.raises(AnchoredConfigError, match="64 hex chars"):
        validate_anchored_config(network="polygon")


def test_cli_analyze_local_mode_skips_anchoring(isolated_cli_env: Path, capsys):
    """Verify `eoa analyze --mode local` persists evidence and explicitly states anchoring was skipped."""
    rc = main(
        [
            "analyze",
            "--text",
            "Transfer funds using our multi-sig escrow PGP verification protocol immediately.",
            "--mode",
            "local",
            "--idempotency-key",
            "cli-run-1",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0

    data = json.loads(out)
    assert data["mode"] == "local"
    assert "skipped" in data["anchoring"].lower()
    assert len(data["results"]) == 1
    assert data["results"][0]["module_id"] == "shadowtrace"
    assert data["results"][0]["deduplicated"] is False

    case_id = data["case_id"]

    # Replay with identical idempotency key -> deduplicated
    rc_replay = main(
        [
            "analyze",
            "--case-id",
            case_id,
            "--text",
            "Transfer funds using our multi-sig escrow PGP verification protocol immediately.",
            "--mode",
            "local",
            "--idempotency-key",
            "cli-run-1",
            "--json",
        ]
    )
    replay_data = json.loads(capsys.readouterr().out)
    assert rc_replay == 0
    assert replay_data["results"][0]["deduplicated"] is True

    # Inspect via `eoa case list` and `eoa case show`
    assert main(["case", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1
    assert listed[0]["case_id"] == case_id

    assert main(["case", "show", case_id, "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert len(shown["evidence"]) == 1

    # Export case zip
    zip_out = isolated_cli_env / "exported_case.zip"
    assert main(["case", "export", case_id, "--output", str(zip_out)]) == 0
    assert zip_out.exists() and zip_out.stat().st_size > 100


def test_cli_modules_command(capsys):
    rc = main(["modules", "--json"])
    assert rc == 0
    mods = json.loads(capsys.readouterr().out)
    ids = {m["module_id"] for m in mods}
    assert {"voiceguard", "shadowtrace", "chaineye"}.issubset(ids)

