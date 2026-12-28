"""In-process forensic modules implementing the EvidenceModule protocol."""
from .chaineye import ChainEyeModule
from .registry import get_module, list_available_modules, register_module_class
from .shadowtrace import ShadowTraceModule
from .voiceguard import VoiceGuardModule

__all__ = [
    "VoiceGuardModule",
    "ShadowTraceModule",
    "ChainEyeModule",
    "get_module",
    "list_available_modules",
    "register_module_class",
]

