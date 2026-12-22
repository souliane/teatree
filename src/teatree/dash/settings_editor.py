"""Model-driven, secret-safe settings GRID for the dashboard.

Walks the pydantic schema (``TeatreeSettingsSchema``) so every config key is listable
and editable with NO hand-kept list — a newly-added setting appears here for free. The
edit path writes through ``global_write.set_global`` (the same seam ``config_setting set``
uses), so the strict coercion and the cross-key checks fire identically.

**One row per setting, one cell.** A row carries one :class:`SettingCell`: the value the active
overlay's resolver serves, whichever tier holds it (a stored overlay row still wins over the
global one until a write folds it), and whether it still equals the shipped default. A cell that
does not is the drift the page exists to make visible. The nav's per-section count answers how
many settings here someone has changed.

**One section per request.** The page is a left nav of sections and a right pane; selecting
a section ``hx-get``s that section alone. :func:`build_settings_sections` is the nav and
:func:`build_settings_group` the pane, both off the SAME tree, so a section the nav offers
always has a pane and the union of the panes is the whole schema.

**The page reads once.** :class:`_Grid` resolves every key's tiers in a single
:func:`~teatree.config.provenance.resolve_settings` call and every row reads out of that, so
a page costs one settings read rather than one per rendered cell.

**A secret value never reaches the response.** :func:`~teatree.core.config_display.is_secret`
(the shared value-masking taxonomy) drives masking here AND on the read-only config surface,
so the two pages apply ONE policy. A secret row's value AND its shipped default are replaced
with ``***`` HERE, before the row enters the view context. Transferring the whole store is a
page of its own (:mod:`teatree.dash.interchange`) — its scope is wider than this grid's.

**The per-setting half is composed, not restated.** Each row holds a
:class:`~teatree.core.setting_control.SettingControl` — the ONE derivation of a key's help
text, shipped default, masking verdict and admissible options. Help text is the same
sentence ``defaults.toml`` carries as that key's comment and
the options are the schema's own admissible set, so a select can never offer a value the
validator refuses, and no second surface can drift into a different answer.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from teatree.config.declared_defaults import declared_defaults
from teatree.config.provenance import ResolvedSetting, resolve_settings
from teatree.config.resolution import resolved_overlay_name
from teatree.config.schema import TeatreeSettingsSchema
from teatree.config.setting_groups import SettingGroupNode, group_leaves, group_slug, group_tree
from teatree.core.config_display import MASKED
from teatree.core.models.config_setting import ConfigValue
from teatree.core.setting_cell import DriftVerdict, SettingCell, env_pin_refusal, settings_write_url, verdict_for
from teatree.core.setting_control import SettingChoice, SettingControl

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class EditableSetting:
    """One ROW of the grid — the setting's control, and its value.

    The per-setting half is COMPOSED, not restated: the control is a
    :class:`~teatree.core.setting_control.SettingControl`, delegated field by field so the
    row template and its readers keep one vocabulary.
    """

    control: SettingControl
    cell: SettingCell

    @property
    def name(self) -> str:
        return self.control.name

    @property
    def help_text(self) -> str:
        return self.control.help_text

    @property
    def shipped_default(self) -> str:
        """``***`` for a secret, ``NO_SHIPPED_DEFAULT`` when the file carries no entry."""
        return self.control.shipped_default

    @property
    def has_shipped_default(self) -> bool:
        return self.control.has_shipped_default

    @property
    def is_secret(self) -> bool:
        return self.control.is_secret

    @property
    def is_safety_posture(self) -> bool:
        return self.control.is_safety_posture

    @property
    def governance(self) -> tuple[str, ...]:
        """The key's governance classes, so the row says WHAT is being flipped."""
        return self.control.governance

    @property
    def choices(self) -> tuple[SettingChoice, ...]:
        """Non-empty -> the cells render as selects."""
        return self.control.choices

    @property
    def drifts(self) -> bool:
        return self.cell.drifts

    @property
    def choice_options(self) -> tuple[tuple[str, str], ...]:
        """The select's (value, label) pairs; a drifted value can go back to its default."""
        restore = (("", "Back to the default"),) if self.cell.drifts else ()
        return (*restore, *((choice.value, choice.label) for choice in self.choices))


@dataclass(frozen=True, slots=True)
class SettingsSection:
    """One entry of the left nav — a leaf group, addressable on its own."""

    label: str
    path: tuple[str, ...]
    slug: str
    key_count: int
    drift_count: int = 0

    @property
    def parent_label(self) -> str:
        """The levels above this leaf, for a nav that shows where a section sits."""
        return " / ".join(self.path[:-1])

    @property
    def nav_href(self) -> str:
        return f"?section={self.slug}"

    @property
    def nav_entry(self) -> tuple[str, str, str]:
        """``(label, href, note)`` for ``ac_master_detail``: where it sits, its keys and how many differ."""
        differ = f" · {self.drift_count} changed" if self.drift_count else ""
        where = f"{self.parent_label} · " if self.parent_label else ""
        settings = "setting" if self.key_count == 1 else "settings"
        return (self.label[:1].upper() + self.label[1:], self.nav_href, f"{where}{self.key_count} {settings}{differ}")


@dataclass(frozen=True, slots=True)
class SettingsGroupView:
    """The right pane — one section's rows, or a visible error (never a 500)."""

    section: SettingsSection | None = None
    settings: tuple[EditableSetting, ...] = ()
    error: str = ""


@dataclass(frozen=True, slots=True)
class SettingsEditorView:
    """The page frame — the nav and the selected section's pane."""

    sections: tuple[SettingsSection, ...] = ()
    group: SettingsGroupView = SettingsGroupView()
    behaviour: tuple[SettingsGroupView, ...] = ()
    error: str = ""

    @property
    def nav_items(self) -> tuple[tuple[str, str, str], ...]:
        return tuple(section.nav_entry for section in self.sections)

    @property
    def current_href(self) -> str:
        return self.group.section.nav_href if self.group.section else ""


@dataclass(frozen=True, slots=True)
class _Grid:
    """The resolution of every requested key, read once for the whole page."""

    resolved: Mapping[str, ResolvedSetting]
    shipped: Mapping[str, ConfigValue]

    def row(self, key: str) -> EditableSetting:
        control = SettingControl(key, self.shipped)
        return EditableSetting(control=control, cell=self._cell(control))

    def _cell(self, control: SettingControl) -> SettingCell:
        resolved = self.resolved[control.key]
        value = control.display_value(resolved.value)
        return SettingCell(
            key=control.key,
            value=value,
            selected=control.wire_value(resolved.value),
            source=resolved.source.value,
            verdict=verdict_for(control, overridden=resolved.is_overridden, value=value),
            unwritable_reason=env_pin_refusal(control.key, resolved.source.value),
            post_url=settings_write_url(control.key),
        )


def _build_grid(keys: Sequence[str]) -> _Grid:
    return _Grid(resolved=resolve_settings(keys, scope=resolved_overlay_name(None)), shipped=declared_defaults())


def _leaves() -> tuple[SettingGroupNode[str], ...]:
    """The schema's key names partitioned into the group tree's leaves, in render order."""
    return group_leaves(group_tree(sorted(TeatreeSettingsSchema.model_fields), key_of=lambda key: key))


def _section(leaf: SettingGroupNode[str], drift_count: int = 0) -> SettingsSection:
    return SettingsSection(
        label=leaf.label,
        path=leaf.path,
        slug=group_slug(leaf.path),
        key_count=len(leaf.rows),
        drift_count=drift_count,
    )


def build_settings_sections() -> tuple[SettingsSection, ...]:
    """The left nav WITHOUT drift counts — the cheap shape, for callers that need paths only.

    Built from the key NAMES alone, so listing it costs no value resolution. The partition
    is total, so every schema key is reachable through exactly one entry.
    """
    return tuple(_section(leaf) for leaf in _leaves())


def _resolved_group(leaf: SettingGroupNode[str], grid: _Grid) -> tuple[SettingsSection, SettingsGroupView]:
    rows = tuple(grid.row(key) for key in leaf.rows)
    section = _section(leaf, sum(row.drifts for row in rows))
    return section, SettingsGroupView(section, rows)


def build_settings_group(slug: str = "") -> SettingsGroupView:
    """One section's grid rows; the first section when *slug* names none."""
    leaves = {group_slug(leaf.path): leaf for leaf in _leaves()}
    leaf = leaves.get(slug) or next(iter(leaves.values()), None)
    if leaf is None:
        return SettingsGroupView(error="settings unavailable — the schema declares no groups")
    try:
        _, group = _resolved_group(leaf, _build_grid(leaf.rows))
    except Exception:
        logger.warning("dash settings group read failed — degrading to an error pane", exc_info=True)
        return SettingsGroupView(section=_section(leaf), error="settings unavailable — read failed")
    return group


def build_settings_editor(slug: str = "", *, basic: bool = False) -> SettingsEditorView:
    """Resolve the requested declaration groups once for the section grid or behaviour summary."""
    try:
        leaves = _leaves()
        if basic:
            leaves = tuple(leaf for leaf in leaves if leaf.path[0] in {"Loops", "Communication", "Gates"})
        grid = _build_grid([key for leaf in leaves for key in leaf.rows])
        groups = [_resolved_group(leaf, grid) for leaf in leaves]
    except Exception:
        logger.warning("dash settings editor read failed — degrading to an error page", exc_info=True)
        return SettingsEditorView(error="settings unavailable — read failed")
    if not groups:
        return SettingsEditorView(error="settings unavailable — the schema declares no groups")
    if basic:
        return SettingsEditorView(behaviour=tuple(group for _, group in groups))
    return SettingsEditorView(
        sections=tuple(section for section, _ in groups),
        group=next((group for section, group in groups if section.slug == slug), groups[0][1]),
    )


def build_setting_row(key: str) -> EditableSetting:
    """One row, re-read after a write — the htmx swap unit, masked by the same policy."""
    return _build_grid([key]).row(key)


__all__ = [
    "MASKED",
    "DriftVerdict",
    "EditableSetting",
    "SettingCell",
    "SettingChoice",
    "SettingsEditorView",
    "SettingsGroupView",
    "SettingsSection",
    "build_setting_row",
    "build_settings_editor",
    "build_settings_group",
    "build_settings_sections",
]
