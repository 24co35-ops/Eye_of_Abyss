"""Unit tests for PR 4: Async task runner, partial failure timeouts, and case_id JSON logging."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

import pytest

from eoa.core.interfaces import ModuleInput
from eoa.core.logging import CaseCorrelatedJSONFormatter, bind_case_id
from eoa.orchestrator import AsyncTaskRunner
from eoa.storage import get_storage_backend
from shared.schemas import EvidenceObject


class _FakeModule:
    def __init__(self, module_id: str, delay_sec: float = 0.05, should_fail: bool = False):
        self._module_id = module_id
        self._delay_sec = delay_sec
        self._should_fail = should_fail

    @property
    def module_id(self) -> str:
        return self._module_id

    @property
    def description(self) -> str:
        return f"Fake {self._module_id}"

    async def is_ready(self) -> bool:
        return True

    async def analyze(self, input_data: ModuleInput) -> EvidenceObject:
        from shared.provenance import Provenance

        await asyncio.sleep(self._delay_sec)
        if self._should_fail:
            raise RuntimeError(f"{self._module_id} exploded")
        return EvidenceObject(
            case_id=input_data.case_id,
            module_id=self._module_id,
            verdict=f"{self._module_id} synthetic verdict",
            verdict_code="SYNTHETIC_OK",
            confidence=0.91,
            confidence_tier="high",
            payload={"active_hours": [14, 15, 16]},
            provenance=Provenance(
                mode="simulated",
                provider=f"test.{self._module_id}",
                model_id="fake-module",
                model_hash="none",
            ),
        )


@pytest.fixture
def isolated_runner_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("EOA_HOME", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("EOA_DATABASE_URL", raising=False)
    return tmp_path


@pytest.mark.asyncio
async def test_concurrent_execution_and_convergence(isolated_runner_env: Path):
    """Verify modules execute concurrently (wall time < sum of delays) and compute convergence."""
    fakes = {
        "voiceguard": _FakeModule("voiceguard", delay_sec=0.15),
        "shadowtrace": _FakeModule("shadowtrace", delay_sec=0.15),
        "chaineye": _FakeModule("chaineye", delay_sec=0.15),
    }
    runner = AsyncTaskRunner(default_timeout=2.0, module_resolver=lambda m: fakes[m])
    backend = get_storage_backend()
    try:
        t0 = time.perf_counter()
        result = await runner.run(
            ["voiceguard", "shadowtrace", "chaineye"],
            ModuleInput(officer_id="ANALYST_1"),
            backend=backend,
            mode="local",
        )
        elapsed = time.perf_counter() - t0

        assert elapsed < 0.40  # Sequential would take >= 0.45s
        assert result.status == "COMPLETED"
        assert result.incomplete is False
        assert len(result.succeeded) == 3
        assert len(result.failed) == 0
        assert result.convergence is not None
        assert result.convergence["convergence_confidence"] > 0

        stored_case = await backend.get_case(result.case_id)
        assert stored_case is not None
        assert len(stored_case.evidence) == 3
        assert stored_case.status == "CONVERGENCE_COMPUTED"
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_partial_failure_timeout_still_returns_other_modules(isolated_runner_env: Path):
    """If ShadowTrace times out, VoiceGuard & ChainEye must still return and persist, marked incomplete."""
    fakes = {
        "voiceguard": _FakeModule("voiceguard", delay_sec=0.05),
        "shadowtrace": _FakeModule("shadowtrace", delay_sec=1.5),
        "chaineye": _FakeModule("chaineye", delay_sec=0.05),
    }
    runner = AsyncTaskRunner(
        default_timeout=2.0,
        module_timeouts={"shadowtrace": 0.12},
        module_resolver=lambda m: fakes[m],
    )
    backend = get_storage_backend()
    try:
        result = await runner.run(
            ["voiceguard", "shadowtrace", "chaineye"],
            ModuleInput(officer_id="ANALYST_1"),
            backend=backend,
            mode="local",
        )

        assert result.status == "PARTIAL_FAILURE"
        assert result.incomplete is True
        assert {o.module_id for o in result.succeeded} == {"voiceguard", "chaineye"}
        assert len(result.failed) == 1
        assert result.failed[0].module_id == "shadowtrace"
        assert result.failed[0].status == "TIMEOUT"
        assert "timed out" in (result.failed[0].error or "")

        stored_case = await backend.get_case(result.case_id)
        assert stored_case is not None
        assert {e.module_id for e in stored_case.evidence} == {"voiceguard", "chaineye"}
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_all_modules_fail_returns_failed_status(isolated_runner_env: Path):
    fakes = {"shadowtrace": _FakeModule("shadowtrace", delay_sec=0.01, should_fail=True)}
    runner = AsyncTaskRunner(default_timeout=1.0, module_resolver=lambda m: fakes[m])
    backend = get_storage_backend()
    try:
        result = await runner.run(
            ["shadowtrace"],
            ModuleInput(),
            backend=backend,
            mode="local",
        )
        assert result.status == "FAILED"
        assert result.incomplete is True
        assert len(result.succeeded) == 0
        assert result.failed[0].status == "FAILED"
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_structured_json_logging_carries_case_id(isolated_runner_env: Path):
    """Every log line emitted during a runner invocation must parse as JSON with case_id."""
    orch_logger = logging.getLogger("eoa.orchestrator")
    captured_records: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured_records.append(self.format(record))

    handler = _ListHandler()
    handler.setFormatter(CaseCorrelatedJSONFormatter())
    orch_logger.addHandler(handler)
    try:
        fakes = {"voiceguard": _FakeModule("voiceguard", delay_sec=0.01)}
        runner = AsyncTaskRunner(default_timeout=1.0, module_resolver=lambda m: fakes[m])
        inp = ModuleInput()
        result = await runner.run(["voiceguard"], inp)

        assert len(captured_records) >= 4
        for raw_line in captured_records:
            parsed: dict[str, Any] = json.loads(raw_line)
            assert parsed["case_id"] == str(result.case_id)
            assert "timestamp" in parsed
            assert "level" in parsed
            assert "message" in parsed
    finally:
        orch_logger.removeHandler(handler)


def test_bind_case_id_context_manager():
    test_logger = logging.getLogger("eoa.test.ctx")
    formatter = CaseCorrelatedJSONFormatter()
    with bind_case_id("case-abc-999"):
        rec = test_logger.makeRecord("eoa.test.ctx", logging.INFO, __file__, 1, "hello", (), None)
        out = json.loads(formatter.format(rec))
        assert out["case_id"] == "case-abc-999"

