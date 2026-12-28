"""Stage 3 check: every service module imports cleanly in a clean interpreter from outside repo root."""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module_name",
    [
        "shared.auth",
        "shared.canonical",
        "shared.provenance",
        "shared.schemas",
        "shared.abi",
        "services.case_engine.main",
        "services.voiceguard.main",
        "services.shadowtrace.main",
        "services.chaineye.main",
    ],
)
def test_clean_interpreter_import(module_name: str, tmp_path):
    """Import every service module in a clean subprocess with no PYTHONPATH override."""
    env = {
        "SYSTEMROOT": "",
        "PATH": "",
        "HOME": str(tmp_path),
        "TMP": str(tmp_path),
        "TEMP": str(tmp_path),
        "SHADOWTRACE_OFFLINE": "1",
    }
    import os
    for k in ("SYSTEMROOT", "PATH", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
        if k in os.environ:
            env[k] = os.environ[k]

    proc = subprocess.run(
        [sys.executable, "-c", f"import importlib; importlib.import_module('{module_name}')"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Failed importing {module_name}:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"

