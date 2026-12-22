"""``manage.py loop_preset`` — list/show/use/auto/create/edit/apply-shipped/delete loop presets.

Backs ``t3 loop preset …``. A preset is a named, owner-editable, DB-stored
loop-state mask; ``use`` activates one as a manual override, ``auto`` clears
it so the schedule decides again. Presets never rewrite ``Loop``/``LoopState``
rows — activation is read-time only. ORM access lives in a management command (the
project's "anything touching the ORM is a management command" rule).
"""

import datetime as dt
import re
from typing import IO, Annotated, Any, NoReturn, cast

import typer
from django.core.exceptions import ValidationError
from django.utils import timezone
from django_typer.management import TyperCommand, command

from teatree.core.colleague_actions import COLLEAGUE_ACTIONS
from teatree.core.machine_output import emit
from teatree.core.mode_resolution import (
    clear_mode_override,
    reject_unattended_posture_write,
    resolve_active_mode,
    set_mode_override,
)
from teatree.core.models import Loop, Mode
from teatree.loops.enable_verdict import effective_verdicts
from teatree.loops.preset_admin import delete_preset
from teatree.loops.preset_editing import PresetEditError, apply_action_edits, apply_entry_edits
from teatree.loops.preset_shipped_apply import apply_shipped_presets, shipped_preset_names
from teatree.loops.preset_status import active_summary
from teatree.utils.stdin_text import text_or_stdin

_DURATION_RE = re.compile(r"^(\d+)([smhd])$")
_DURATION_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _parse_duration(raw: str) -> dt.timedelta:
    match = _DURATION_RE.match(raw.strip())
    if match is None:
        msg = f"invalid --for duration {raw!r}; use forms like 2h, 30m, 1d"
        raise ValueError(msg)
    return dt.timedelta(seconds=int(match.group(1)) * _DURATION_UNIT_SECONDS[match.group(2)])


def _parse_expiry(raw: str) -> dt.datetime | None:
    """Resolve an expiry spec: a TTL (``2h``) from now, else an ISO-8601 instant, else ``None``.

    The one ``--for``/``--until`` input accepts either spelling — a relative TTL or an
    absolute instant — so the two-flag alias never depends on which name the user typed.
    """
    try:
        return timezone.now() + _parse_duration(raw)
    except ValueError:
        return _parse_iso(raw)


def _refusal_text(exc: Exception) -> str:
    """A ``ValidationError``'s message without Django's list-of-one wrapping."""
    messages = getattr(exc, "messages", None)
    return " ".join(messages) if messages else str(exc)


def _resolved_line() -> str:
    """The resolved mode and the layer that decided it."""
    resolved = resolve_active_mode()
    return f"mode={resolved.name} source={resolved.source}"


def _unknown_entry_loops(entries: dict[str, bool]) -> list[str]:
    """Entry keys that name no existing ``Loop`` — a warn-not-refuse validation hint."""
    known = set(Loop.objects.values_list("name", flat=True))
    return sorted(name for name in entries if name not in known)


class Command(TyperCommand):
    help = "List/show/use/auto/create/edit/delete loop presets."

    @command(name="list")
    def list_presets(self, *, json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False) -> None:
        """List every preset with its scope, entry count, and the ACTIVE marker."""
        active = active_summary()
        active_name = active.name if active is not None else ""
        presets = list(Mode.objects.all())
        payload = [_preset_row(preset, active_name) for preset in presets]
        if not presets:
            human = "No presets defined. Run `t3 setup` to seed the defaults."
        else:
            lines = ["presets:"]
            for preset in presets:
                marker = " *ACTIVE*" if preset.name == active_name else ""
                lines.append(f"  {preset.name:<16} {preset.entry_count} entries{marker}")
                if preset.description:
                    lines.append(f"      {preset.description}")
            human = "\n".join(lines)
        self._emit({"active": active_name, "presets": payload}, human, json_output=json_output)

    @command(name="show")
    def show(
        self,
        name: Annotated[str, typer.Argument(help="Preset to show; omit for the active preset + WHY.")] = "",
        *,
        json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
    ) -> None:
        """Show a named preset, or (no arg) the active preset + WHY + per-loop verdict table."""
        if name:
            self._show_named(name, json_output=json_output)
        else:
            self._show_active(json_output=json_output)

    @command(name="use")
    def use(
        self,
        name: Annotated[str, typer.Argument(help="Preset to activate as a manual override.")],
        *,
        lift_by: Annotated[
            str, typer.Option("--lift-by", help="When you expect to lift it (2h/30m/1d or ISO-8601) — advisory.")
        ] = "",
        reason: Annotated[str, typer.Option("--reason", help="Why this posture is in force. Required.")] = "",
        json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
    ) -> None:
        """Activate *name* as the manual override — it holds until someone clears it.

        Routes through :func:`set_mode_override`, the ONE override write chokepoint the
        dash switch also uses. Nothing expires it: ``--lift-by`` is shown with the
        override and is never a TTL.
        """
        reason = text_or_stdin(reason)
        if Mode.objects.by_name(name) is None:
            self._refuse(f"no preset named {name!r} — run `t3 loop preset list`", json_output=json_output)
        expected_lift_at = self._resolve_lift_by(lift_by, json_output=json_output)
        try:
            set_mode_override(name, reason=reason, expected_lift_at=expected_lift_at)
        except (ValueError, ValidationError) as exc:
            self._refuse(_refusal_text(exc), json_output=json_output)
        lift = "" if expected_lift_at is None else f", lift by {expected_lift_at.isoformat()}"
        self._emit(
            {
                "preset": name,
                "expected_lift_at": expected_lift_at.isoformat() if expected_lift_at else None,
                "reason": reason,
            },
            f"loop preset {name!r} active ({reason}{lift}). {_resolved_line()}",
            json_output=json_output,
        )

    @command(name="auto")
    def auto(self, *, json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False) -> None:
        """Clear the manual override so the active schedule / default mode decides again."""
        try:
            cleared = clear_mode_override()
        except ValidationError as exc:
            self._refuse(_refusal_text(exc), json_output=json_output)
        message = (
            "cleared the manual override — the schedule decides again." if cleared else "no manual override was set."
        )
        self._emit({"cleared": cleared}, f"{message} {_resolved_line()}", json_output=json_output)

    @command(name="create")
    def create(
        self,
        name: Annotated[str, typer.Argument(help="New preset name (slug).")],
        *,
        set_: Annotated[list[str], typer.Option("--set", help="Entry edit <loop>=on|off (repeatable).")] = [],  # noqa: B006 — typer Option default — idiomatic mutable default for a repeatable flag
        description: Annotated[str, typer.Option("--description", help="Human description.")] = "",
    ) -> None:
        """Create a new preset from its ``--set`` entries."""
        description = text_or_stdin(description)
        if Mode.objects.by_name(name) is not None:
            self._refuse(f"preset {name!r} already exists — use `edit`", json_output=False)
        preset = Mode.objects.create(
            name=name,
            entries=self._entries_from_edits({}, set_, preset_name=name, json_output=False),
            description=description,
        )
        self._emit_preset_saved(preset, json_output=False)

    @command(name="edit")
    def edit(
        self,
        name: Annotated[str, typer.Argument(help="Preset to edit.")],
        *,
        set_: Annotated[list[str], typer.Option("--set", help="Entry edit <loop>=on|off|inherit (repeatable).")] = [],  # noqa: B006 — typer Option default — idiomatic mutable default for a repeatable flag
        action: Annotated[list[str], typer.Option("--action", help="<colleague action>=allow|hold (repeatable).")] = [],  # noqa: B006 — typer Option default — idiomatic mutable default for a repeatable flag
        description: Annotated[str, typer.Option("--description", help="Replace the description.")] = "",
    ) -> None:
        """Edit a preset's entries, colleague-action allow-list and description in place."""
        description = text_or_stdin(description)
        preset = Mode.objects.by_name(name)
        if preset is None:
            self._refuse(f"no preset named {name!r}", json_output=False)
        preset.entries = self._entries_from_edits(preset.entries, set_, preset_name=preset.name, json_output=False)
        had_every_action = preset.allows_every_action
        try:
            if action:
                reject_unattended_posture_write(f"editing the colleague actions of preset {name!r}", authorized_by="")
            preset.allowed_actions = apply_action_edits(preset.allowed_actions, action)
        except (PresetEditError, ValidationError) as exc:
            self._refuse(_refusal_text(exc), json_output=False)
        if had_every_action and not preset.allows_every_action:
            self.stderr.write(f"NOTE  {name!r} no longer allows '*': posts in the owner's name are held under it.")
        if description:
            preset.description = description
        preset.save()
        self._emit_preset_saved(preset, json_output=False)

    @command(name="delete")
    def delete(
        self,
        name: Annotated[str, typer.Argument(help="Preset to delete.")],
        *,
        confirm: Annotated[str, typer.Option("--confirm", help="Typed phrase; required for a shipped preset.")] = "",
        json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
    ) -> None:
        """Delete a preset — refused while anything still names it; a shipped one needs ``--confirm``.

        Routed through the shared :func:`teatree.loops.preset_admin.delete_preset` seam so
        the CLI honours the same referrer refusal the dashboard enforces.
        """
        try:
            delete_preset(name, confirm=confirm)
        except PresetEditError as exc:
            self._refuse(str(exc), json_output=json_output)
        self._emit({"deleted": name}, f"deleted preset {name!r}.", json_output=json_output)

    @command(name="apply-shipped")
    def apply_shipped(
        self,
        names: Annotated[list[str] | None, typer.Argument(help="Presets to set; default every shipped preset.")] = None,
        *,
        dry_run: Annotated[bool, typer.Option("--dry-run", help="Report what would change; write nothing.")] = False,
        json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
    ) -> None:
        """Set presets to what defaults.toml ships for them; a second run changes nothing."""
        try:
            results = apply_shipped_presets(names or shipped_preset_names(), dry_run=dry_run)
        except (PresetEditError, ValidationError) as exc:
            self._refuse(_refusal_text(exc), json_output=json_output)
        verb = "would change" if dry_run else "changed"
        lines = []
        for result in results:
            changes = [*result.loops, *result.actions]
            lines.append(
                f"preset {result.preset}: {verb} {len(changes)}" if changes else f"preset {result.preset}: matches"
            )
            lines += [f"  {change}" for change in changes]
        payload = {
            "dry_run": dry_run,
            "presets": [{"name": r.preset, "loops": r.loops, "actions": r.actions} for r in results],
        }
        self._emit(payload, "\n".join(lines), json_output=json_output)

    def _show_named(self, name: str, *, json_output: bool) -> None:
        preset = Mode.objects.by_name(name)
        if preset is None:
            self._refuse(f"no preset named {name!r}", json_output=json_output)
        unknown = _unknown_entry_loops(preset.entries)
        lines = [f"preset {preset.name}: {preset.description}"]
        lines += [
            f"  {loop_name:<22} {'on' if value else 'off'}" for loop_name, value in sorted(preset.entries.items())
        ]
        if unknown:
            lines.append(f"  WARN entries name unknown loops: {', '.join(unknown)}")
        lines += _action_lines(preset)
        self._emit(_preset_detail(preset, unknown), "\n".join(lines), json_output=json_output)

    def _show_active(self, *, json_output: bool) -> None:
        now = timezone.now()
        summary = active_summary(now)
        verdicts = effective_verdicts(now)
        if summary is None:
            lines = ["active preset: none (no override, no active schedule) — loops run per base config."]
        else:
            until = "" if summary.until is None else f", until {summary.until.isoformat()}"
            lines = [f"active preset: {summary.name}  (why: {summary.reason}{until})"]
        lines.append(_resolved_line())
        lines.append("per-loop effective verdict:")
        for verdict in verdicts:
            state = "run" if verdict.admitted else "masked"
            lines.append(f"  {verdict.name:<22} {state:<7} [{verdict.layer}] {verdict.detail}")
        resolved = resolve_active_mode(now)
        unresolved = resolved.reason if resolved.fail_open else ""
        lines += _action_lines(resolved.mode, unresolved=unresolved)
        self._emit(
            {
                "active": _summary_payload(summary),
                "mode": resolved.name,
                "source": resolved.source,
                "loops": [
                    {"name": v.name, "admitted": v.admitted, "layer": v.layer, "detail": v.detail} for v in verdicts
                ],
                "actions": _action_payload(resolved.mode, unresolved=bool(unresolved)),
                "owner_name_posts": _owner_name_posts(resolved.mode, unresolved=bool(unresolved)),
                "unresolved": unresolved,
                "tune": _tune_command(resolved.mode.name),
            },
            "\n".join(lines),
            json_output=json_output,
        )

    def _resolve_lift_by(self, lift_by: str, *, json_output: bool) -> dt.datetime | None:
        if not lift_by:
            return None
        parsed = _parse_expiry(lift_by)
        if parsed is None:
            self._refuse(f"invalid --lift-by {lift_by!r}; use a TTL (2h/30m/1d) or ISO-8601", json_output=json_output)
        return parsed

    def _entries_from_edits(
        self, entries: object, edits: list[str], *, preset_name: str, json_output: bool
    ) -> dict[str, bool]:
        try:
            return apply_entry_edits(entries, edits, preset_name=preset_name)
        except ValueError as exc:
            self._refuse(str(exc), json_output=json_output)

    def _emit_preset_saved(self, preset: Mode, *, json_output: bool) -> None:
        unknown = _unknown_entry_loops(preset.entries)
        message = f"saved preset {preset.name!r} ({preset.entry_count} entries)."
        if unknown:
            message += f" WARN entries name unknown loops: {', '.join(unknown)}"
        self._emit(_preset_detail(preset, unknown), message, json_output=json_output)

    def _emit(self, payload: dict[str, Any], message: str, *, json_output: bool) -> None:
        emit(
            payload,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=message,
        )

    def _refuse(self, message: str, *, json_output: bool) -> NoReturn:
        emit(
            {"error": message},
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=f"ERROR  {message}",
        )
        raise SystemExit(2)


def _preset_row(preset: Mode, active_name: str) -> dict[str, Any]:
    return {
        "name": preset.name,
        "description": preset.description,
        "entry_count": preset.entry_count,
        "active": preset.name == active_name,
    }


def _preset_detail(preset: Mode, unknown: list[str]) -> dict[str, Any]:
    return {
        "name": preset.name,
        "description": preset.description,
        "entries": preset.entries,
        "unknown_loops": unknown,
        "allowed_actions": preset.allowed_actions,
        "actions": _action_payload(preset),
        "owner_name_posts": _owner_name_posts(preset, unresolved=False),
        "tune": _tune_command(preset.name),
    }


def _owner_name_posts(preset: Mode, *, unresolved: bool) -> str:
    """Posts in the owner's name fail closed on an unresolved preset, whatever its row says."""
    return "allowed" if preset.allows_every_action and not unresolved else "held"


def _action_payload(preset: Mode, *, unresolved: bool = False) -> list[dict[str, Any]]:
    return [
        {
            "name": action.name,
            "loop": action.loop,
            "description": action.description,
            "allowed": unresolved or preset.allows(action.name),
        }
        for action in COLLEAGUE_ACTIONS
    ]


def _tune_command(name: str) -> str:
    return f"t3 loop preset edit {name} --action <action>=allow|hold"


def _action_lines(preset: Mode, *, unresolved: str = "") -> list[str]:
    """The colleague actions the preset allows and holds, beside the per-loop verdicts."""
    lines = [f"colleague actions under {preset.name}:"]
    if unresolved:
        lines.append(
            f"  WARN the active preset could not be resolved ({unresolved}): selection admits every action, "
            "posts in the owner's name are held"
        )
    for action in COLLEAGUE_ACTIONS:
        state = "allowed" if unresolved or preset.allows(action.name) else "held"
        lines.append(f"  {state:<8} {action.name:<27} [{action.loop}] {action.description}")
    if _owner_name_posts(preset, unresolved=bool(unresolved)) == "allowed":
        voice = "allowed"
    else:
        voice = "held (only a resolved preset allowing '*' posts in the owner's name)"
    lines.extend(
        (
            f"  posts in the owner's name: {voice}",
            f"  tune: {_tune_command(preset.name)}",
        )
    )
    return lines


def _summary_payload(summary: object) -> dict[str, Any] | None:
    if summary is None:
        return None
    return {
        "name": summary.name,  # ty: ignore[unresolved-attribute]
        "layer": summary.layer,  # ty: ignore[unresolved-attribute]
        "reason": summary.reason,  # ty: ignore[unresolved-attribute]
        "until": summary.until.isoformat() if summary.until else None,  # ty: ignore[unresolved-attribute]
    }


def _parse_iso(raw: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)
