"""Registry for discovering and instantiating in-process evidence modules."""

from __future__ import annotations

from typing import Type

from eoa.core.interfaces import EvidenceModule
from .chaineye import ChainEyeModule
from .shadowtrace import ShadowTraceModule
from .voiceguard import VoiceGuardModule

_MODULE_FACTORIES: dict[str, Type[EvidenceModule]] = {
    "voiceguard": VoiceGuardModule,
    "shadowtrace": ShadowTraceModule,
    "chaineye": ChainEyeModule,
}

_INSTANCES: dict[str, EvidenceModule] = {}


def register_module_class(module_id: str, cls: Type[EvidenceModule]) -> None:
    """Register a custom module class for in-process discovery."""
    _MODULE_FACTORIES[module_id.lower()] = cls


def get_module(module_id: str) -> EvidenceModule:
    """Retrieve or instantiate a singleton in-process module instance by ID."""
    key = module_id.lower().strip()
    if key not in _INSTANCES:
        factory = _MODULE_FACTORIES.get(key)
        if not factory:
            raise KeyError(f"No in-process module registered with ID '{module_id}'. Available: {list(_MODULE_FACTORIES.keys())}")
        _INSTANCES[key] = factory()
    return _INSTANCES[key]


def list_available_modules() -> list[str]:
    """Return all available module IDs."""
    return sorted(list(_MODULE_FACTORIES.keys()))

