"""Concurrent in-process async task runner with per-module timeouts and partial failure reporting."""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Optional
from uuid import UUID, uuid4

from eoa.core.interfaces import AnalysisError, EvidenceModule, ModuleInput
from eoa.core.logging import bind_case_id, get_case_logger
from eoa.modules import get_module
from eoa.orchestrator.convergence import compute_signals
from eoa.storage import SQLStorageBackend
from shared.schemas import EvidenceObject

logger = get_case_logger("eoa.orchestrator")

RunStatus = Literal["COMPLETED", "PARTIAL_FAILURE", "FAILED"]
ModuleStatus = Literal["SUCCEEDED", "TIMEOUT", "FAILED"]


@dataclass
class ModuleOutcome:
    """Result or failure state of an individual forensic module execution."""

    module_id: str
    status: ModuleStatus
    duration_ms: float
    evidence: Optional[EvidenceObject] = None
    error: Optional[str] = None
    deduplicated: bool = False


@dataclass
class OrchestrationResult:
    """Aggregate concurrent execution report across requested forensic modules."""

    case_id: UUID
    status: RunStatus
    incomplete: bool
    outcomes: dict[str, ModuleOutcome] = field(default_factory=dict)
    convergence: Optional[dict[str, Any]] = None

    @property
    def succeeded(self) -> list[ModuleOutcome]:
        return [o for o in self.outcomes.values() if o.status == "SUCCEEDED"]

    @property
    def failed(self) -> list[ModuleOutcome]:
        return [o for o in self.outcomes.values() if o.status != "SUCCEEDED"]


class AsyncTaskRunner:
    """In-process async orchestrator replacing Celery/Redis for concurrent module analysis."""

    def __init__(
        self,
        default_timeout: Optional[float] = None,
        module_timeouts: Optional[dict[str, float]] = None,
        module_resolver: Optional[Callable[[str], EvidenceModule]] = None,
    ):
        env_timeout = os.getenv("EOA_MODULE_TIMEOUT", "").strip()
        resolved_default = (
            default_timeout
            if default_timeout is not None
            else (float(env_timeout) if env_timeout else 30.0)
        )
        self.default_timeout = max(0.05, float(resolved_default))
        self.module_timeouts = {k.lower(): float(v) for k, v in (module_timeouts or {}).items()}
        self._resolve_module = module_resolver or get_module

    def timeout_for(self, module_id: str) -> float:
        return self.module_timeouts.get(module_id.lower(), self.default_timeout)

    async def _run_module(
        self,
        module_id: str,
        module_input: ModuleInput,
        case_id: UUID,
    ) -> ModuleOutcome:
        timeout_sec = self.timeout_for(module_id)
        started = time.perf_counter()
        logger.info(
            "Starting module analysis",
            extra={"case_id": str(case_id), "module_id": module_id, "timeout_sec": timeout_sec},
        )
        try:
            mod = self._resolve_module(module_id)
            ev = await asyncio.wait_for(mod.analyze(module_input), timeout=timeout_sec)
            elapsed = (time.perf_counter() - started) * 1000.0
            logger.info(
                "Module analysis succeeded",
                extra={
                    "case_id": str(case_id),
                    "module_id": module_id,
                    "duration_ms": round(elapsed, 2),
                    "verdict_code": ev.verdict_code,
                    "confidence": ev.confidence,
                },
            )
            return ModuleOutcome(
                module_id=module_id,
                status="SUCCEEDED",
                duration_ms=round(elapsed, 2),
                evidence=ev,
            )
        except asyncio.TimeoutError:
            elapsed = (time.perf_counter() - started) * 1000.0
            msg = f"Module '{module_id}' timed out after {timeout_sec:.2f}s"
            logger.error(
                msg,
                extra={
                    "case_id": str(case_id),
                    "module_id": module_id,
                    "status": "TIMEOUT",
                    "duration_ms": round(elapsed, 2),
                },
            )
            return ModuleOutcome(
                module_id=module_id,
                status="TIMEOUT",
                duration_ms=round(elapsed, 2),
                error=msg,
            )
        except (AnalysisError, Exception) as exc:
            elapsed = (time.perf_counter() - started) * 1000.0
            msg = str(exc)
            logger.error(
                "Module analysis failed: %s",
                msg,
                extra={
                    "case_id": str(case_id),
                    "module_id": module_id,
                    "status": "FAILED",
                    "duration_ms": round(elapsed, 2),
                },
            )
            return ModuleOutcome(
                module_id=module_id,
                status="FAILED",
                duration_ms=round(elapsed, 2),
                error=msg,
            )

    async def run(
        self,
        module_ids: list[str],
        module_input: ModuleInput,
        backend: Optional[SQLStorageBackend] = None,
        mode: str = "local",
        idempotency_prefix: Optional[str] = None,
    ) -> OrchestrationResult:
        """Execute all requested modules concurrently, persist partial/full results, compute convergence."""
        case_id = module_input.case_id or uuid4()
        bound_input = module_input.model_copy(update={"case_id": case_id})

        with bind_case_id(case_id):
            logger.info(
                "Orchestrating concurrent module analysis",
                extra={"modules": module_ids, "mode": mode},
            )

            if backend is not None:
                existing = await backend.get_case(case_id)
                if existing is None:
                    await backend.create_case(
                        case_id=case_id,
                        created_by=bound_input.officer_id,
                        complainant_type="cli_investigation",
                        modules_assigned=module_ids,
                        mode=mode,
                    )

            outcomes_list = await asyncio.gather(
                *[self._run_module(mod_id, bound_input, case_id) for mod_id in module_ids],
                return_exceptions=False,
            )

            outcomes: dict[str, ModuleOutcome] = {o.module_id: o for o in outcomes_list}

            # Persist succeeded outcomes atomically
            if backend is not None:
                for outcome in outcomes_list:
                    if outcome.status == "SUCCEEDED" and outcome.evidence is not None:
                        idem = (
                            f"{idempotency_prefix}:{outcome.module_id}"
                            if idempotency_prefix
                            else None
                        )
                        persisted, dedup = await backend.submit_evidence(
                            outcome.evidence,
                            idempotency_key=idem,
                            auto_create_case=False,
                            mode=mode,
                        )
                        outcome.evidence = persisted
                        outcome.deduplicated = dedup

            succeeded_outcomes = [o for o in outcomes_list if o.status == "SUCCEEDED" and o.evidence]
            failed_outcomes = [o for o in outcomes_list if o.status != "SUCCEEDED"]

            convergence: Optional[dict[str, Any]] = None
            if len(succeeded_outcomes) >= 2:
                ev_dicts = [
                    {"module_id": o.module_id, "payload": o.evidence.payload or {}}  # type: ignore[union-attr]
                    for o in succeeded_outcomes
                ]
                convergence = compute_signals(ev_dicts)
                if backend is not None:
                    await backend.save_convergence(case_id, convergence)

            if not failed_outcomes:
                status: RunStatus = "COMPLETED"
                incomplete = False
            elif succeeded_outcomes:
                status = "PARTIAL_FAILURE"
                incomplete = True
            else:
                status = "FAILED"
                incomplete = True

            logger.info(
                "Orchestration finished",
                extra={
                    "status": status,
                    "incomplete": incomplete,
                    "succeeded_count": len(succeeded_outcomes),
                    "failed_count": len(failed_outcomes),
                },
            )

            return OrchestrationResult(
                case_id=case_id,
                status=status,
                incomplete=incomplete,
                outcomes=outcomes,
                convergence=convergence,
            )
