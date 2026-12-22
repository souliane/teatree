"""The one way a core test chooses which overlays core finds: every bound copy of ``overlay_entry_points`` answers.

Core reads the overlay through ``teatree.config.discovery.overlay_entry_points``, and several modules bind that
function at import, so patching one module misses the others. These helpers patch every loaded binding at once,
with zero, one or several stand-in entry points.
"""

import importlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint

import pytest

from teatree.config import discovery
from teatree.config.discovery import overlay_entry_points

GROUP = "teatree.overlays"
_REAL = discovery.overlay_entry_points
_BINDERS = (
    "teatree.agent_sandbox.t3_routes",
    "teatree.config.discovery",
    "teatree.config.overlay_code_defaults",
    "teatree.core.overlay_loader",
    "teatree.core.worktree.clone_paths",
)


@dataclass
class OverlayAnswer:
    """A stand-in for ``overlay_entry_points`` that records how often core asked."""

    entry_points: tuple[EntryPoint, ...]
    calls: list[None] = field(default_factory=list)

    def __call__(self) -> tuple[EntryPoint, ...]:
        self.calls.append(None)
        return self.entry_points


def overlay_entry_point(name: str, value: str = "") -> EntryPoint:
    """An entry point for overlay *name*, its class path derived from the name unless given."""
    return EntryPoint(name, value or f"{name.replace('-', '_')}.overlay:Overlay", GROUP)


def answer_overlays(monkeypatch: pytest.MonkeyPatch, *entry_points: EntryPoint) -> OverlayAnswer:
    """For the rest of the test, core finds exactly *entry_points*."""
    for name in _BINDERS:
        importlib.import_module(name)
    answer = OverlayAnswer(tuple(entry_points))
    for module in list(sys.modules.values()):
        bound = vars(module).get("overlay_entry_points") if hasattr(module, "__dict__") else None
        if bound is _REAL or isinstance(bound, OverlayAnswer):
            monkeypatch.setattr(module, "overlay_entry_points", answer)
    return answer


def every_overlay_core_can_load() -> tuple[EntryPoint, ...]:
    """The built-in default and the overlay this test session selected in its place."""
    return (discovery.BUILT_IN_OVERLAY, *overlay_entry_points())


@contextmanager
def answering_overlays(*entry_points: EntryPoint) -> Iterator[OverlayAnswer]:
    """Within the block, core finds exactly *entry_points*."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        yield answer_overlays(monkeypatch, *entry_points)
