"""VoiceGuard __init__ — expose public API."""
from .artifacts import generate_artifacts
from .model import (
    ECAPATDNN,
    AudioResult,
    ECAPAStub,
    WindowResult,
    aggregate_windows,
    get_device_info,
    infer_window,
    load_models,
)

__all__ = [
    "ECAPATDNN",
    "AudioResult",
    "ECAPAStub",
    "WindowResult",
    "aggregate_windows",
    "generate_artifacts",
    "get_device_info",
    "infer_window",
    "load_models",
]
