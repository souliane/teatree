"""Read model for the preset matrix: every loop and every colleague action against every preset at once.

One row per loop (or action), one column per preset, each cell the stored on/off (or
allow/hold) with a mark where it differs from what ``defaults.toml`` ships. A toggle posts
to the same seams ``t3 loop preset edit`` uses; nothing here writes.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from teatree.core.colleague_actions import ALL_ACTIONS, COLLEAGUE_ACTIONS, listed_allows
from teatree.core.models import Loop, Mode
from teatree.dash.loop_labels import loop_labels, loop_token_use
from teatree.loops.preset_editing import ENTRY_OFF, ENTRY_ON
from teatree.loops.preset_seed import PresetSpec, default_preset_specs

#: The shipped postures, widest first; a preset an operator created follows them by name.
PRESET_ORDER: tuple[str, ...] = ("present", "afk", "maintenance", "token-outage", "off")


@dataclass(frozen=True, slots=True)
class LoopCell:
    preset: str
    on: bool
    #: What ``defaults.toml`` ships for this cell; ``None`` for a preset that does not ship.
    shipped: bool | None

    @property
    def differs(self) -> bool:
        return self.shipped is not None and self.shipped != self.on

    @property
    def toggle_to(self) -> str:
        return ENTRY_OFF if self.on else ENTRY_ON


@dataclass(frozen=True, slots=True)
class LoopMatrixRow:
    loop: str
    labels: tuple[str, ...]
    period: str
    description: str
    uses_tokens: str
    cells: tuple[LoopCell, ...]


@dataclass(frozen=True, slots=True)
class ActionCell:
    preset: str
    allowed: bool
    #: Allowed only because the preset allows every action (``*``).
    via_all: bool
    shipped: bool | None

    @property
    def differs(self) -> bool:
        return self.shipped is not None and self.shipped != self.allowed

    @property
    def toggle_to(self) -> str:
        return "hold" if self.allowed else "allow"


@dataclass(frozen=True, slots=True)
class ActionMatrixRow:
    name: str
    description: str
    loop: str
    loop_labels: tuple[str, ...]
    cells: tuple[ActionCell, ...]


@dataclass(frozen=True, slots=True)
class LoopMatrix:
    presets: tuple[str, ...]
    loops: tuple[LoopMatrixRow, ...]
    #: The ``*`` row: whether a preset allows every action, and with it posts in the owner's name.
    owner_voice: tuple[ActionCell, ...]
    actions: tuple[ActionMatrixRow, ...]

    def switches(self, preset: str) -> tuple[tuple[LoopMatrixRow, LoopCell], ...]:
        """Each loop with its switch in one preset; none for a preset that is not stored."""
        if preset not in self.presets:
            return ()
        at = self.presets.index(preset)
        return tuple((row, row.cells[at]) for row in self.loops)


def build_loop_matrix(stored_presets: Iterable[Mode], stored_loops: Iterable[Loop]) -> LoopMatrix:
    """Every loop and colleague action against every stored preset."""
    presets = sorted(stored_presets, key=_preset_rank)
    loops_by_name = sorted(stored_loops, key=lambda loop: loop.name)
    shipped = {spec.name: spec for spec in default_preset_specs()}
    labels = loop_labels(loops_by_name)
    tokens = loop_token_use()
    loops = tuple(
        LoopMatrixRow(
            loop=loop.name,
            labels=labels.get(loop.name, ()),
            period=loop.cadence_label,
            description=loop.description,
            uses_tokens=tokens.get(loop.name, "unknown"),
            cells=tuple(
                LoopCell(
                    preset=preset.name,
                    on=preset.state_for(loop.name),
                    shipped=(shipped[preset.name].entries.get(loop.name) is True) if preset.name in shipped else None,
                )
                for preset in presets
            ),
        )
        for loop in loops_by_name
    )
    return LoopMatrix(
        presets=tuple(preset.name for preset in presets),
        loops=loops,
        owner_voice=tuple(_action_cell(preset, ALL_ACTIONS, shipped) for preset in presets),
        actions=tuple(
            ActionMatrixRow(
                name=action.name,
                description=action.description,
                loop=action.loop,
                loop_labels=labels.get(action.loop, ()),
                cells=tuple(_action_cell(preset, action.name, shipped) for preset in presets),
            )
            for action in COLLEAGUE_ACTIONS
        ),
    )


def _action_cell(preset: Mode, name: str, shipped: dict[str, PresetSpec]) -> ActionCell:
    stored = preset.allowed_actions if isinstance(preset.allowed_actions, list) else []
    spec = shipped.get(preset.name)
    return ActionCell(
        preset=preset.name,
        allowed=preset.allows(name) if name != ALL_ACTIONS else preset.allows_every_action,
        via_all=name != ALL_ACTIONS and ALL_ACTIONS in stored,
        shipped=None if spec is None else listed_allows(spec.allowed_actions, name),
    )


def _preset_rank(preset: Mode) -> tuple[int, str]:
    rank = PRESET_ORDER.index(preset.name) if preset.name in PRESET_ORDER else len(PRESET_ORDER)
    return rank, preset.name


__all__ = ["PRESET_ORDER", "LoopMatrix", "build_loop_matrix"]
