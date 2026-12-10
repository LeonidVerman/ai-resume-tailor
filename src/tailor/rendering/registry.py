"""Rendering engines by name."""
from __future__ import annotations

from tailor.rendering.engines.flow import FlowEngine
from tailor.rendering.engines.legacy import LegacyEngine
from tailor.rendering.interface import RenderingEngine

DEFAULT_ENGINE = LegacyEngine.name

_ENGINES = {
    LegacyEngine.name: LegacyEngine,
    FlowEngine.name: FlowEngine,
}


def get_engine(name: str = DEFAULT_ENGINE) -> RenderingEngine:
    if name not in _ENGINES:
        raise ValueError(f"Unknown rendering engine {name!r}. Available: {sorted(_ENGINES)}")
    return _ENGINES[name]()
