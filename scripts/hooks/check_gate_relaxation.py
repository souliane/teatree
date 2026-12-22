"""Pre-commit hook: anti-relaxation + tach-soundness gate (BLUEPRINT §17.6).

Refuses a commit whose STAGED diff relaxes a lint/coverage constraint or a tach
module boundary without the sanctioned relax marker — a new unjustified
``# noqa``, a new ``per-file-ignores`` / coverage ``omit`` entry, a lowered
``fail_under``, a committed ``--no-verify``, or a new tach / import-linter
boundary exemption (``# tach-ignore``, ``ignore_imports``, an ``unchecked``,
``utility`` or ``exclude`` entry, a loosened ``root_module``). Findings key off
the diff's ADDED lines, so the boilerplate baseline present before the gate was
deployed is exempt for free; ``# noqa`` findings are additionally diff-aware — a
code already suppressed on a line at base is not flagged when it reappears
because sibling codes were stripped, only a genuinely-new suppression is.

The staged diff is read against a base this hook NAMES rather than inherits
(:mod:`teatree.quality.diff_base`). Mid-merge a bare ``git diff --cached`` shows
the incoming side's changes as this commit's, so the gate charged whoever
resolved a merge for suppressions they did not write.

Enforcement (§17.6.5 WARN-not-hardfail): a BLOCK finding refuses the commit; a
WARN finding (possible test vacuity — a fuzzy heuristic) prints advisory-only
and never fails. A relaxation is allowed by a ``# gate-relax[<kind>]: <reason>``
comment on the relaxed line itself, which covers that finding only and is the one
allowance CI sees. Never-lockout: the ``ALLOW_GATE_RELAX=<reason>`` env marker
(a non-empty reason) lets one local commit through, and the ``gate_relaxation_gate_enabled``
kill-switch disables the gate entirely — resolved DB-first through
``get_effective_settings`` (the canonical resolver every sibling gate uses), so a
DB ``config_setting set gate_relaxation_gate_enabled false`` actuates the hook.
The diff scan is the fast Django-free
pre-check: only a finding worth acting on pays the Django bootstrap for the
kill-switch read. Any internal error FAILS OPEN — a gate bug must never wedge a
commit.
"""

import os
import sys
from functools import partial

# Importable because prek runs this as ``uv run python`` with teatree installed;
# the scan engine is pure and lives in the teatree package (single source of
# truth shared with ``t3 tool gate-relaxation``).
from teatree.quality import diff_base
from teatree.quality.gate_relaxation import ALLOWED, BLOCK, WARN, RelaxationFinding, scan_relaxation

_ALLOW_ENV = "ALLOW_GATE_RELAX"


def _gate_enabled() -> bool:
    """Resolve ``gate_relaxation_gate_enabled`` via the canonical DB-first resolver.

    Reads the kill-switch through ``get_effective_settings`` — the same DB-home
    resolver every sibling gate consults (see ``check_snapshot_baseline``) — so a
    DB ``config_setting set gate_relaxation_gate_enabled false`` actuates the hook.
    Requires Django, so the caller reads
    it only once the diff scan has surfaced a finding worth acting on; the DB read
    fails safe to the dataclass default (ENABLED) when Django/the DB is
    unavailable, so only an explicit ``false`` disables the gate.
    """
    from teatree.config import get_effective_settings
    from teatree.utils.django_bootstrap import ensure_django

    ensure_django()
    return bool(get_effective_settings().gate_relaxation_gate_enabled)


def _staged_diff(base: diff_base.DiffBase) -> tuple[str, diff_base.DiffBase] | None:
    """The staged diff against *base* with that base, or ``None`` when git could not produce it."""
    diff = diff_base.staged_diff(base, "--src-prefix=a/", "--dst-prefix=b/")
    return None if diff is None else (diff, base)


def _scan(staged: tuple[str, diff_base.DiffBase]) -> list[RelaxationFinding]:
    diff, base = staged
    return scan_relaxation(diff, base_files=partial(diff_base.files_under, base.ref))


def _authored_findings() -> list[RelaxationFinding]:
    """Relaxations THIS commit's author introduced, not ones a merge brought in.

    Keyed on ``(kind, path, line)`` — the fields that identify the relaxation
    itself. ``message`` is deliberately excluded because it can quote the base
    it was measured against (``fail_under`` lowered "from 90" against the branch
    tip but "from 95" against the incoming side), which would make the two scans
    disagree and silently drop a floor the operator really did lower.
    """
    return diff_base.authored_findings(
        _scan,
        _staged_diff,
        key=lambda finding: (finding.kind, finding.path, finding.line),
    )


def _scan_and_decide(findings: list[RelaxationFinding]) -> int:
    if not findings:
        return 0
    if not _gate_enabled():
        return 0
    for finding in (f for f in findings if f.severity == WARN):
        print(f"WARN: {finding.path}: {finding.message}", file=sys.stderr)
    for finding in (f for f in findings if f.severity == ALLOWED):
        print(f"NOTE: {finding.path}: {finding.message}\n      {finding.line}")
    blocking = [f for f in findings if f.severity == BLOCK]
    if not blocking:
        return 0
    marker = os.environ.get(_ALLOW_ENV, "").strip()
    if marker:
        print(f"NOTE: gate-relaxation allowed via {_ALLOW_ENV}={marker!r} — {len(blocking)} relaxation(s) sanctioned.")
        return 0
    print("BLOCKED: anti-relaxation gate (§17.6) — this commit relaxes a gate/tach constraint:")
    for finding in blocking:
        print(f"  - {finding.path}: {finding.message} [{finding.kind}]")
        if finding.line:
            print(f"      {finding.line}")
    print(
        "\nFix the underlying issue (refactor, restore the floor, remove the suppression), or if the\n"
        "relaxation is genuinely justified and human-approved, end the relaxed line with the comment\n"
        "`# gate-relax[<kind>]: <reason>`, the kind in brackets above.\n"
    )
    return 1


def main() -> int:
    try:
        return _scan_and_decide(_authored_findings())
    except diff_base.StagedDiffUnreadableError as exc:
        print(f"ERROR: anti-relaxation gate: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — fail-open: a scan bug must never wedge commits repo-wide.
        print(f"WARN: anti-relaxation gate errored — failing open: {exc}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
