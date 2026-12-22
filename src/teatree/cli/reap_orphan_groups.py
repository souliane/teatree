"""``t3 tool reap-orphan-groups`` — reclaim the capacity a leaderless group is holding.

The command the doctor's WARN names. It is DRY-RUN by default, because the plan is the part
an operator reads and the signal is the part they authorise.

Only a group numbered in THIS namespace is ever signalled. A pid read from ``/host-proc``
belongs to the host's namespace, where the same integer names a different process here, so
those are refused with the host command printed instead — sending a signal by that number
from inside a container reaches whatever local process happens to hold it.

SIGTERM only, with no escalation to SIGKILL. A survivor is reported rather than force-killed, because a group that
ignores TERM is doing something the operator should look at.

A survivor is read from ``/proc`` rather than from ``os.killpg(pgid, 0)``, which succeeds for
a group whose every member is a zombie — so on any host whose pid 1 does not reap (a
container started without an init), a SUCCESSFUL reap reported itself as a survivor.

Exit 1 means a requested reap was not proven: a refused group, a signal that failed, a group
that survived, a table this venue could not read, or a requested group the survey did not list
that is still alive or could not be checked. A survey that could not read part of the box never
claims the box is clear.
"""

import os
import signal
import time
from collections.abc import Iterable
from dataclasses import dataclass

import typer

from teatree.core.cleanup.orphan_process_groups import (
    ORPHAN_GROUP_MIN_AGE_HOURS,
    GroupMember,
    OrphanGroup,
    live_group_members,
    survey_orphan_groups,
    venue_ancestry_pgids,
)

#: Never reaped, as ``(program, required-argument-substring)``. Matched against the
#: PROGRAM WORD — never the whole command line, which carries the directory the process
#: happened to run from: on a box whose checkouts all sit under a path containing the
#: product name, a substring test over the command line protects every process on the
#: machine and the reaper silently becomes a no-op. An empty needle means the program
#: alone is enough. A fixed list on purpose — an operator-emptiable safety list is a
#: footgun with no upside.
_PROTECTED: tuple[tuple[str, str], ...] = (
    ("t3", ""),
    ("claude", ""),
    ("node", ""),
    ("docker-init", ""),
    ("python", "teatree"),
    ("python3", "teatree"),
    ("uv", "teatree"),
)

#: Upper bound on the wait for the group to die, shared by the whole batch. Generous because
#: only a genuine survivor pays it: a signalled group that exits ends the poll at once, and a
#: saturated box does not reschedule a TERMed spinner promptly.
_TERM_GRACE_SECONDS = 30.0
_POLL_SECONDS = 0.05
_INIT_PGID = 1
_NO_GROUP_FOUND = "No leaderless process group is holding capacity on this box."
_NO_GROUP_FOUND_IN_PART = (
    "No leaderless process group found in what this venue could read; "
    "the BLIND lines above are what it could not see, so this is not proof the box is clear."
)
_PROC_UNREADABLE = "could not verify: this venue's own /proc is unreadable"


@dataclass(frozen=True, slots=True)
class _Outcome:
    message: str
    proven: bool


def refusal_for(group: OrphanGroup, *, protected_pgids: set[int]) -> str:
    """Why this group may not be signalled from here, or ``""`` when it may."""
    if not group.signalable:
        return f"pids are numbered in another namespace — run: {group.remedy()}"
    if group.pgid <= _INIT_PGID:
        return f"pgid {group.pgid} is the init group"
    if group.pgid in protected_pgids:
        return "this process's own group or an ancestor's — reaping it would kill the reaper"
    for member in group.members:
        match = _protected_match(member)
        if match:
            return f"member pid {member.pid} ({member.program}) matches the never-reap rule {match!r}"
    return ""


def _protected_match(member: GroupMember) -> str:
    """The never-reap rule this member trips, or ``""``."""
    program = member.program
    arguments = " ".join(member.argv[1:])
    for name, needle in _PROTECTED:
        if program.startswith(name) and (not needle or needle in arguments):
            return f"{name} {needle}".strip()
    return ""


def _term(pgid: int) -> _Outcome | None:
    """SIGTERM the group; ``None`` once signalled, an outcome when there is nothing left to verify."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return _Outcome("already gone", proven=True)
    except OSError as exc:
        return _Outcome(f"could not signal: {exc}", proven=False)
    return None


def _exit_report(pgid: int, *, deadline: float) -> str:
    """``""`` once the group holds no live member, else why the reap cannot be claimed."""
    while True:
        survivors = live_group_members(pgid)
        if survivors is None:
            return _PROC_UNREADABLE
        if not survivors:
            return ""
        if time.monotonic() >= deadline:
            listed = ", ".join(str(pid) for pid in survivors)
            return f"SURVIVED SIGTERM — pids {listed} — inspect it before forcing it down"
        time.sleep(_POLL_SECONDS)


def reap_orphan_groups(
    pgid: list[int] | None = typer.Option(None, "--pgid", help="Only this group (repeatable)."),
    *,
    apply_now: bool = typer.Option(False, "--apply", help="Actually SIGTERM; default is a dry run."),
    min_age_hours: float = typer.Option(
        ORPHAN_GROUP_MIN_AGE_HOURS, "--min-age-hours", help="Hours a leaderless group must have run to be reported."
    ),
) -> None:
    """Report — and with ``--apply`` reclaim — process groups whose leader is gone."""
    requested = set(pgid or ())
    survey = survey_orphan_groups(min_age_seconds=min_age_hours * 3600)
    for gap in survey.gaps:
        typer.echo(f"BLIND  {gap}")
    groups = [group for group in survey.groups if not requested or group.pgid in requested]
    failed = _name_unlisted(requested - {group.pgid for group in survey.groups})
    if groups:
        failed |= _plan(groups, protected_pgids=venue_ancestry_pgids(), apply_now=apply_now, requested=bool(requested))
    elif not requested:
        typer.echo(_NO_GROUP_FOUND_IN_PART if survey.gaps else _NO_GROUP_FOUND)
    if failed:
        raise typer.Exit(code=1)


def _name_unlisted(pgids: Iterable[int]) -> bool:
    """One line per requested group the survey did not list; True iff any is alive or unverifiable."""
    failed = False
    for pgid in sorted(pgids):
        live = live_group_members(pgid)
        if live is None:
            typer.echo(f"pgid {pgid}: {_PROC_UNREADABLE}")
            failed = True
        elif live:
            listed = ", ".join(str(pid) for pid in live)
            typer.echo(
                f"pgid {pgid}: not reaped — not a leaderless, burning group past the reap age (live pids {listed})"
            )
            failed = True
        else:
            typer.echo(f"pgid {pgid}: no live process in this venue's /proc — nothing to reap")
    return failed


def _plan(groups: list[OrphanGroup], *, protected_pgids: set[int], apply_now: bool, requested: bool) -> bool:
    """Print (and optionally execute) one line per group; True iff the run must exit 1."""
    reapable: list[OrphanGroup] = []
    refused = False
    for group in groups:
        refusal = refusal_for(group, protected_pgids=protected_pgids)
        if refusal:
            refused = True
            typer.echo(f"REFUSED  {group.report()}\n         {refusal}")
            continue
        reapable.append(group)
        typer.echo(f"{'REAPING   ' if apply_now else 'WOULD REAP'}  {group.report()}")
    refused_by_request = refused and requested
    if not apply_now:
        if reapable:
            typer.echo(f"Dry run — re-run with --apply to SIGTERM {len(reapable)} group(s).")
        return refused_by_request
    return not _execute(reapable) or refused_by_request


def _execute(groups: list[OrphanGroup]) -> bool:
    """SIGTERM each group and print its outcome; True iff every reap is proven."""
    termed = {group.pgid: _term(group.pgid) for group in groups}
    deadline = time.monotonic() + _TERM_GRACE_SECONDS
    proven = True
    for group in groups:
        outcome = termed[group.pgid] or _verified(group, deadline=deadline)
        typer.echo(f"         pgid {group.pgid}: {outcome.message}")
        proven = proven and outcome.proven
    return proven


def _verified(group: OrphanGroup, *, deadline: float) -> _Outcome:
    problem = _exit_report(group.pgid, deadline=deadline)
    if problem:
        return _Outcome(problem, proven=False)
    return _Outcome(f"reclaimed ({group.cpu_seconds / 3600:.1f} CPU-hours stopped)", proven=True)


def register(app: typer.Typer) -> None:
    """Register this module's ``t3 tool`` command(s) onto *app* (called from ``cli/__init__``)."""
    app.command("reap-orphan-groups")(reap_orphan_groups)
