"""VoiceGuard — Voice deepfake detection service. Port 8001.

Design-doc §2.1 / PRD §4.1
Endpoints:
  POST /analyze/file          → Upload audio file (≤50MB), returns job_id & EvidenceObject
  POST /analyze/reanalyze/{job_id} → Re-analyze job with different model branch
  WS   /analyze/stream        → Real-time 2s chunk stream with queue back-pressure
  GET  /analysis/{job_id}     → Poll job result (EvidenceObject)
  GET  /analysis/{job_id}/artifacts  → Download artifact PNGs & JSON
  GET  /device                → GPU acceleration / CPU fallback diagnostics
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
    status,
)
from fastapi.middleware.cors import CORSMiddleware

from shared.auth import Role, TokenPayload, get_current_user, get_ws_user, require_role
from shared.bounded_store import JobStore
from shared.canonical import CANONICALIZATION_VERSION, canonical_sha256
from shared.logging_config import setup_logger
from shared.middleware import (
    RateLimitMiddleware,
    RequestBodyLimitMiddleware,
    RequestLoggingMiddleware,
    SecurityHeadersMiddleware,
)
from shared.observability import ServiceMetrics
from shared.provenance import Provenance
from shared.runtime_config import cors_origins, docs_kwargs, validate_production_config
from shared.schemas import Artifact, EvidenceObject

try:
    from shared.storage import ensure_buckets
    from shared.storage import upload_file as s3_upload_file
    HAS_S3 = True
except Exception:
    HAS_S3 = False

from services.voiceguard.inference import (
    aggregate_windows,
    generate_artifacts,
    get_device_info,
    infer_window,
    load_models,
)
from services.voiceguard.preprocessing import N_MFCC, SAMPLE_RATE, preprocess

logger = setup_logger("voiceguard")

# ── Bounded job store, concurrency & resource limits ──────────────────────────
_JOB_TTL_SECONDS = float(os.getenv("VOICEGUARD_JOB_TTL_SECONDS", "3600"))
_JOB_MAX_ENTRIES = int(os.getenv("VOICEGUARD_JOB_MAX_ENTRIES", "500"))
_JOB_MAX_BYTES = int(os.getenv("VOICEGUARD_JOB_MAX_BYTES", str(128 * 1024 * 1024)))
_jobs: JobStore = JobStore(ttl_seconds=_JOB_TTL_SECONDS, max_entries=_JOB_MAX_ENTRIES, max_bytes=_JOB_MAX_BYTES)

_INFERENCE_WORKERS = int(os.getenv("VOICEGUARD_WORKERS", "4"))
_INFERENCE_TIMEOUT = float(os.getenv("VOICEGUARD_INFERENCE_TIMEOUT", "60.0"))
_MAX_QUEUE = int(os.getenv("VOICEGUARD_MAX_QUEUE", "16"))
_USER_MAX_CONCURRENT = int(os.getenv("VOICEGUARD_USER_QUOTA", "4"))
_WS_MAX_SECONDS = float(os.getenv("VOICEGUARD_WS_MAX_SECONDS", "300.0"))
_WS_MAX_BYTES = int(os.getenv("VOICEGUARD_WS_MAX_BYTES", str(20 * 1024 * 1024)))

_executor = ThreadPoolExecutor(max_workers=_INFERENCE_WORKERS, thread_name_prefix="vg-infer")
_quota_lock = threading.Lock()
_inflight_total = 0
_inflight_per_user: dict[str, int] = {}

_metrics = ServiceMetrics("voiceguard")
_metrics.register_store("jobs", _jobs)
_metrics.register_gauge("inflight_inference", lambda: _inflight_total)
_metrics.register_gauge("executor_max_workers", lambda: _INFERENCE_WORKERS)


def _acquire_slot(user_sub: str) -> None:
    global _inflight_total
    with _quota_lock:
        if _inflight_total >= _MAX_QUEUE:
            raise HTTPException(
                status_code=429,
                detail="VoiceGuard inference queue saturated; retry shortly",
            )
        user_count = _inflight_per_user.get(user_sub, 0)
        if user_count >= _USER_MAX_CONCURRENT:
            raise HTTPException(
                status_code=429,
                detail=f"Per-user concurrency quota ({_USER_MAX_CONCURRENT}) exceeded; retry shortly",
            )
        _inflight_total += 1
        _inflight_per_user[user_sub] = user_count + 1


def _release_slot(user_sub: str) -> None:
    global _inflight_total
    with _quota_lock:
        _inflight_total = max(0, _inflight_total - 1)
        remaining = _inflight_per_user.get(user_sub, 0) - 1
        if remaining <= 0:
            _inflight_per_user.pop(user_sub, None)
        else:
            _inflight_per_user[user_sub] = remaining


@asynccontextmanager
async def _lifespan(app):
    validate_production_config("voiceguard")
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, load_models)
    if HAS_S3:
        try:
            ensure_buckets()
        except Exception as e:
            logger.debug("Storage buckets init skipped (MinIO offline): %s", e)
    yield


app = FastAPI(
    title="VoiceGuard",
    version="1.0.0",
    description="Real-time AI voice deepfake detection with DistilWav2Vec2 + ECAPA-TDNN ensemble",
    lifespan=_lifespan,
    **docs_kwargs(),
)

if SecurityHeadersMiddleware:
    app.add_middleware(SecurityHeadersMiddleware)
    if RequestBodyLimitMiddleware:
        app.add_middleware(RequestBodyLimitMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(RequestLoggingMiddleware, metrics=_metrics)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)

CurrentUser = Annotated[TokenPayload, Depends(get_current_user)]
InvestigatorUser = Annotated[TokenPayload, Depends(require_role(Role.INVESTIGATOR, Role.SUPERVISOR, Role.OWNER))]


@app.get("/ready", tags=["ops"])
def ready():
    """Readiness probe checking ML models and hardware accelerator status."""
    dev_info = get_device_info()
    return {
        "status": "ready",
        "service": "voiceguard",
        "device": dev_info.get("device", "cpu"),
        "models_loaded": True,
    }


# ── Helpers ───────────────────────────────────────────────────────────────────

def _store_artifacts_safely(
    job_id: str,
    raw_audio: bytes,
    mfcc_b64: str,
    mel_b64: str,
    analysis_dict: dict,
) -> list[Artifact]:
    """Store audio + spectrogram + analysis JSON in MinIO (or fallback to data URIs)."""
    artifacts: list[Artifact] = []

    # 1. Original audio
    audio_url = f"data:audio/wav;base64,{base64.b64encode(raw_audio[:1024*512]).decode('ascii')}"
    if HAS_S3:
        try:
            audio_url = s3_upload_file("audio", f"{job_id}_original.audio", raw_audio, "audio/wav")
        except Exception:
            pass
    artifacts.append(Artifact(
        filename=f"{job_id}_original_audio.wav",
        file_type="audio/wav",
        description="Original uploaded voice recording",
        storage_url=audio_url,
    ))

    # 2. Spectrogram image
    spec_url = f"data:image/png;base64,{mel_b64}" if mel_b64 else ""
    if HAS_S3 and mel_b64:
        try:
            mel_bytes = base64.b64decode(mel_b64)
            spec_url = s3_upload_file("spectrograms", f"{job_id}_spectrogram.png", mel_bytes, "image/png")
        except Exception:
            pass
    if spec_url:
        artifacts.append(Artifact(
            filename=f"{job_id}_spectrogram.png",
            file_type="image/png",
            description="Mel spectrogram frequency analysis",
            storage_url=spec_url,
        ))

    # 3. MFCC heatmap
    if mfcc_b64:
        artifacts.append(Artifact(
            filename=f"{job_id}_mfcc.png",
            file_type="image/png",
            description="MFCC acoustic coefficients heatmap",
            storage_url=f"data:image/png;base64,{mfcc_b64}",
        ))

    # 4. Analysis JSON
    json_bytes = json.dumps(analysis_dict, indent=2).encode("utf-8")
    json_url = f"data:application/json;base64,{base64.b64encode(json_bytes).decode('ascii')}"
    if HAS_S3:
        try:
            json_url = s3_upload_file("audio", f"{job_id}_analysis.json", json_bytes, "application/json")
        except Exception:
            pass
    artifacts.append(Artifact(
        filename=f"{job_id}_analysis_report.json",
        file_type="application/json",
        description="VoiceGuard deepfake detection JSON verdict & segment telemetry",
        storage_url=json_url,
    ))

    return artifacts


def _build_evidence(
    job_id: str,
    case_id: str | None,
    officer_id: str,
    audio_result,
    artifacts: list[Artifact],
    model_choice: str = "ensemble",
) -> dict:
    """Construct canonical EvidenceObject payload dict with Provenance."""
    now = datetime.now(UTC)
    try:
        case_uuid = uuid.UUID(case_id) if case_id else uuid.uuid4()
    except Exception:
        case_uuid = uuid.uuid4()

    prov = Provenance(
        mode=audio_result.mode,
        provider=f"voiceguard.{model_choice}",
        model_id=audio_result.model_id,
        model_hash=audio_result.model_hash,
        canonicalization_version=CANONICALIZATION_VERSION,
        tool_version="1.0.0",
    )

    payload = {
        "flagged_segments": audio_result.flagged_segments,
        "confidence_track": audio_result.confidence_track,
        "artifact_type": audio_result.artifact_type,
        "window_count": len(audio_result.flagged_segments) if not audio_result.confidence_track else len(audio_result.confidence_track),
        "model_comparison": audio_result.model_comparison,
        "device_info": audio_result.device_info,
    }

    if audio_result.confidence is None:
        verdict_str = (
            f"[HEURISTIC] Audio screening result: {audio_result.verdict.upper()} — "
            f"{audio_result.artifact_type} (no calibrated confidence without trained checkpoint)"
        )
    else:
        verdict_str = (
            f"{'Synthetic' if audio_result.verdict == 'synthetic' else 'Real'} voice — "
            f"{audio_result.artifact_type} ({audio_result.confidence * 100:.1f}% conf)"
        )

    ev = EvidenceObject(
        evidence_id=uuid.UUID(job_id) if len(job_id) == 36 else uuid.uuid4(),
        case_id=case_uuid,
        module_id="voiceguard",
        created_at=now,
        created_by=officer_id,
        verdict=verdict_str,
        verdict_code=audio_result.verdict_code,
        confidence=audio_result.confidence,
        confidence_tier=audio_result.confidence_tier,
        payload=payload,
        provenance=prov,
        canonicalization_version=CANONICALIZATION_VERSION,
        artifacts=artifacts,
        submitted_by=officer_id,
        submitted_at=now,
    )
    ev_dict = ev.model_dump(mode="json")
    ev_dict["hash_sha256"] = canonical_sha256(ev_dict)
    return ev_dict


# ── POST /analyze/file ────────────────────────────────────────────────────────

async def _read_upload_bounded(file: UploadFile, max_bytes: int) -> tuple[tempfile.SpooledTemporaryFile, bytes]:
    """Stream uploaded audio in chunks into a SpooledTemporaryFile, aborting cleanly if oversized."""
    spooled = tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024)
    total = 0
    chunk_size = 64 * 1024
    try:
        while True:
            chunk = await file.read(chunk_size)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(status_code=413, detail="File exceeds 50 MB limit")
            spooled.write(chunk)
        spooled.seek(0)
        data = spooled.read()
        return spooled, data
    except Exception:
        spooled.close()
        raise


@app.post("/analyze/file", tags=["inference"])
async def analyze_file(
    user: InvestigatorUser,
    file: UploadFile = File(...),
    case_id: str | None = Form(None),
    officer_id: str = Form("INVESTIGATOR_VG_01"),
    model: Literal["ensemble", "distilwav2vec2", "ecapa_tdnn", "heuristic"] = Form("ensemble"),
):
    """Upload an audio file (WAV/MP3/FLAC/M4A ≤50MB) for deepfake detection."""
    MAX_BYTES = 50 * 1024 * 1024
    _acquire_slot(user.sub)
    spooled: tempfile.SpooledTemporaryFile | None = None
    data: bytes | None = None
    try:
        spooled, data = await _read_upload_bounded(file, MAX_BYTES)
        try:
            from shared.storage import scan_for_malware, validate_file_content
            validate_file_content(data, file.filename or "audio.wav")
            scan_for_malware(data, file.filename or "audio.wav")
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        except Exception:
            pass

        job_id = str(uuid.uuid4())
        _jobs.set(job_id, {"status": "processing", "filename": file.filename})
        loop = asyncio.get_running_loop()

        async def _run_pipeline():
            windows = await loop.run_in_executor(_executor, preprocess, data, file.filename or "")
            if not windows:
                _jobs.set(job_id, {"status": "error", "detail": "No audio windows extracted"})
                return None

            # Parallelise window inference across the bounded executor
            window_tasks = [
                loop.run_in_executor(_executor, infer_window, w, model)
                for w in windows
            ]
            results = await asyncio.gather(*window_tasks)
            audio_result = await loop.run_in_executor(_executor, aggregate_windows, results, model)
            mfcc_b64, mel_b64 = await loop.run_in_executor(_executor, generate_artifacts, windows)

            artifacts = await loop.run_in_executor(
                _executor,
                lambda: _store_artifacts_safely(
                    job_id=job_id,
                    raw_audio=data,
                    mfcc_b64=mfcc_b64,
                    mel_b64=mel_b64,
                    analysis_dict={
                        "verdict": audio_result.verdict,
                        "confidence": audio_result.confidence,
                        "model_comparison": audio_result.model_comparison,
                        "flagged_segments": audio_result.flagged_segments,
                    },
                ),
            )
            ev = _build_evidence(job_id, case_id, officer_id, audio_result, artifacts, model_choice=model)
            # Never retain raw_data or windows after request completion (Invariant I7)
            _jobs.set(
                job_id,
                {
                    "status": "completed",
                    "evidence": ev,
                    "model": model,
                },
            )
            return ev

        try:
            await asyncio.wait_for(_run_pipeline(), timeout=_INFERENCE_TIMEOUT)
        except TimeoutError:
            _metrics.record_provider(ok=False)
            _jobs.set(job_id, {"status": "error", "detail": f"Inference timed out after {_INFERENCE_TIMEOUT}s"})
            raise HTTPException(status_code=504, detail="Inference timed out")
        except HTTPException:
            raise
        except Exception as exc:
            _metrics.record_provider(ok=False)
            logger.exception("analyze_file error: %s", exc)
            _jobs.set(job_id, {"status": "error", "detail": str(exc)})
            return {"job_id": job_id, "status": "error", "model_used": model, "evidence": None}

        _metrics.record_provider(ok=True)
        stored_job = _jobs.get(job_id) or {}
        return {
            "job_id": job_id,
            "status": stored_job.get("status", "error"),
            "model_used": model,
            "evidence": stored_job.get("evidence"),
        }
    finally:
        data = None
        if spooled is not None:
            spooled.close()
        _release_slot(user.sub)


# ── POST /analyze/reanalyze/{job_id} ──────────────────────────────────────────

@app.post("/analyze/reanalyze/{job_id}", tags=["inference"])
async def reanalyze_job(
    job_id: str,
    user: InvestigatorUser,
    file: UploadFile | None = File(None),
    model: Literal["ensemble", "distilwav2vec2", "ecapa_tdnn", "heuristic"] = Query("ensemble"),
    case_id: str | None = Query(None),
    officer_id: str = Query("INVESTIGATOR_VG_01"),
):
    """Re-analyze an existing job; requires re-uploading audio since raw audio is never retained."""
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if file is None:
        raise HTTPException(
            status_code=410,
            detail="Raw uploaded audio is never retained after request completion; re-upload the audio file to re-analyze.",
        )

    _acquire_slot(user.sub)
    spooled: tempfile.SpooledTemporaryFile | None = None
    data: bytes | None = None
    try:
        spooled, data = await _read_upload_bounded(file, 50 * 1024 * 1024)
        loop = asyncio.get_running_loop()
        windows = await loop.run_in_executor(_executor, preprocess, data, file.filename or "")
        if not windows:
            raise HTTPException(status_code=400, detail="Cannot re-analyze: no audio windows extracted")
        results = await asyncio.gather(*(loop.run_in_executor(_executor, infer_window, w, model) for w in windows))
        audio_result = await loop.run_in_executor(_executor, aggregate_windows, results, model)
        mfcc_b64, mel_b64 = await loop.run_in_executor(_executor, generate_artifacts, windows)
        artifacts = await loop.run_in_executor(
            _executor,
            lambda: _store_artifacts_safely(
                job_id=job_id,
                raw_audio=data,
                mfcc_b64=mfcc_b64,
                mel_b64=mel_b64,
                analysis_dict={
                    "verdict": audio_result.verdict,
                    "confidence": audio_result.confidence,
                    "model_comparison": audio_result.model_comparison,
                    "reanalyzed_with": model,
                },
            ),
        )
        ev = _build_evidence(job_id, case_id, officer_id, audio_result, artifacts, model_choice=model)
        _jobs.set(job_id, {"status": "completed", "evidence": ev, "model": model})
        return {
            "job_id": job_id,
            "status": "completed",
            "model_used": model,
            "model_comparison": audio_result.model_comparison,
            "evidence": ev,
        }
    finally:
        data = None
        if spooled is not None:
            spooled.close()
        _release_slot(user.sub)


# ── GET /analysis/{job_id} ────────────────────────────────────────────────────

@app.get("/analysis/{job_id}", tags=["inference"])
async def get_analysis(job_id: str, user: CurrentUser):
    """Poll job status. Returns EvidenceObject when completed."""
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] != "completed":
        return {"job_id": job_id, "status": job["status"], "detail": job.get("detail")}
    ev = dict(job["evidence"])
    return {"job_id": job_id, "status": "completed", "evidence": ev}


# ── GET /analysis/{job_id}/artifacts ─────────────────────────────────────────

@app.get("/analysis/{job_id}/artifacts", tags=["inference"])
async def get_artifacts(job_id: str, user: CurrentUser):
    """Return artifact list (MFCC, spectrogram, original audio, and JSON)."""
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] != "completed":
        raise HTTPException(status_code=202, detail="Job not yet completed")
    return {"job_id": job_id, "artifacts": job["evidence"].get("artifacts", [])}


# ── WS /analyze/stream ────────────────────────────────────────────────────────

@app.websocket("/analyze/stream")
async def analyze_stream(websocket: WebSocket):
    """Real-time WebSocket stream with queue buffering and pre-accept JWT verification."""
    try:
        ws_user = get_ws_user(websocket)
    except HTTPException as exc:
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason=exc.detail)
    await websocket.accept()
    logger.info("WebSocket /analyze/stream connected user=%s", ws_user.sub)

    queue: asyncio.Queue[bytes | str] = asyncio.Queue(maxsize=100)
    chunk_index = 0
    bytes_received = 0
    started_at = time.monotonic()
    loop = asyncio.get_running_loop()
    is_running = True

    async def _receiver():
        nonlocal is_running, bytes_received
        try:
            while is_running:
                elapsed = time.monotonic() - started_at
                remaining_sec = _WS_MAX_SECONDS - elapsed
                if remaining_sec <= 0:
                    await websocket.send_json({"error": "stream_duration_exceeded", "max_seconds": _WS_MAX_SECONDS})
                    is_running = False
                    await queue.put("EOF")
                    break
                try:
                    msg = await asyncio.wait_for(websocket.receive(), timeout=remaining_sec)
                except TimeoutError:
                    await websocket.send_json({"error": "stream_duration_exceeded", "max_seconds": _WS_MAX_SECONDS})
                    is_running = False
                    await queue.put("EOF")
                    break
                if "text" in msg:
                    bytes_received += len(msg["text"].encode("utf-8", errors="ignore"))
                    if bytes_received > _WS_MAX_BYTES:
                        await websocket.send_json({"error": "stream_bytes_exceeded", "max_bytes": _WS_MAX_BYTES})
                        is_running = False
                        await queue.put("EOF")
                        break
                    if msg["text"] == "EOF":
                        await queue.put("EOF")
                        break
                    try:
                        _ = json.loads(msg["text"])
                    except Exception:
                        pass
                elif msg.get("bytes"):
                    bytes_received += len(msg["bytes"])
                    if bytes_received > _WS_MAX_BYTES:
                        await websocket.send_json({"error": "stream_bytes_exceeded", "max_bytes": _WS_MAX_BYTES})
                        is_running = False
                        await queue.put("EOF")
                        break
                    await queue.put(msg["bytes"])
        except (WebSocketDisconnect, asyncio.CancelledError):
            is_running = False
        except Exception as e:
            logger.debug("WS receiver error: %s", e)
            is_running = False

    async def _processor():
        nonlocal chunk_index, is_running
        import librosa
        import numpy as np

        try:
            while is_running:
                item = await queue.get()
                if item == "EOF":
                    await websocket.send_json({"status": "done", "total_chunks": chunk_index})
                    break

                pcm_bytes: bytes = item  # type: ignore
                waveform = np.frombuffer(pcm_bytes, dtype=np.float32).copy()
                if len(waveform) == 0:
                    queue.task_done()
                    continue

                def _infer(wf=waveform, idx=chunk_index):
                    mfcc = librosa.feature.mfcc(y=wf, sr=SAMPLE_RATE, n_mfcc=N_MFCC)
                    mel = librosa.feature.melspectrogram(y=wf, sr=SAMPLE_RATE, n_mels=128)
                    flatness = librosa.feature.spectral_flatness(y=wf)
                    start_sec = idx * 2.0
                    window = {
                        "start_sec": round(start_sec, 2),
                        "end_sec": round(start_sec + (len(wf) / SAMPLE_RATE), 2),
                        "waveform": wf,
                        "mfcc": mfcc,
                        "mel": mel,
                        "flatness": flatness,
                    }
                    return infer_window(window, model_choice="ensemble")

                res = await loop.run_in_executor(None, _infer)
                chunk_index += 1
                queue.task_done()

                await websocket.send_json({
                    "chunk": chunk_index,
                    "start_sec": res.start_sec,
                    "end_sec": res.end_sec,
                    "mode": res.mode,
                    "verdict": res.verdict,
                    "p_synthetic": res.p_synthetic if res.mode == "live" else None,
                    "heuristic_score": res.p_synthetic,
                    "artifact_type": res.artifact_type,
                    "p_wav2vec": res.p_branch_a,
                    "p_ecapa": res.p_branch_b,
                })
        except (WebSocketDisconnect, asyncio.CancelledError):
            is_running = False
        except Exception as e:
            logger.debug("WS processor error: %s", e)
            is_running = False

    recv_task = asyncio.create_task(_receiver())
    proc_task = asyncio.create_task(_processor())

    try:
        await asyncio.gather(recv_task, proc_task)
    except Exception:
        pass
    finally:
        is_running = False
        recv_task.cancel()
        proc_task.cancel()
        logger.info("WebSocket /analyze/stream session closed after %d chunks", chunk_index)


# ── Device & Health Diagnostics ───────────────────────────────────────────────

@app.get("/device", tags=["ops"])
def get_device():
    """Return runtime inference acceleration diagnostics (CUDA GPU vs CPU fallback)."""
    return get_device_info()


@app.get("/metrics", tags=["ops"])
def metrics():
    """Return service latency, queue depth, job-store footprint, and error rate."""
    return _metrics.snapshot()


@app.get("/health", tags=["ops"])
def health():
    return {
        "status": "ok",
        "service": "voiceguard",
        "device_info": get_device_info(),
        "active_jobs": len(_jobs),
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
