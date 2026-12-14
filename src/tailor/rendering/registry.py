"""Rendering engines by name."""
from __future__ import annotations

from tailor.rendering.engines.flow import FlowEngine
from tailor.rendering.engines.legacy import LegacyEngine
from tailor.rendering.interface import RenderingEngine

DEFAULT_ENGINE = LegacyEngine.name
# The engine that renders documents of each kind in production.
ENGINE_FOR_SOURCE = {"docx": LegacyEngine.name, "pdf": FlowEngine.name}

_ENGINES = {
    LegacyEngine.name: LegacyEngine,
    FlowEngine.name: FlowEngine,
}


def engine_for(source_kind: str) -> RenderingEngine:
    """The production engine for documents of *source_kind* ("docx" or "pdf")."""
    return get_engine(ENGINE_FOR_SOURCE[source_kind])


def get_engine(name: str = DEFAULT_ENGINE) -> RenderingEngine:
    if name not in _ENGINES:
        raise ValueError(f"Unknown rendering engine {name!r}. Available: {sorted(_ENGINES)}")
    return _ENGINES[name]()
