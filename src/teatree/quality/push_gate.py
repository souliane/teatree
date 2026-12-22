"""The push-gate driver: plan the two scoped sweeps, then run them.

The push-stage hook must never run the whole local suite. This
module turns a diff into a :class:`PushGatePlan` — either whole-tree FULL (the
    default branch on a FULL trigger) or SCOPED to the changed files —
and :func:`run_push_gate` executes the two engines behind it:

*   Engine A — the ``--doctest-modules`` sweep, scoped to the changed
    ``src/teatree/**/*.py`` (doctest failures are LOCAL to the changed module, so
    no import graph is needed; the non-local cases are FULL triggers).
*   Engine B — the ast-grep regression scan, scoped to the changed src + test files
    (:func:`teatree.quality.regression_scan.scan_findings` with ``paths=``).

Safety doctrine (mirrors :mod:`teatree.quality.changed_set`): over-run is free,
under-run is a false green. Every uncertainty ⇒ FULL. A missing ast-grep engine is
DEFERRED to the CI backstop with a LOUD notice — never silently green, never a
wedged push; CI's whole-tree scan is the guarantor. The whole-tree CI backstop is
never on the push path alone.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from teatree.quality.affected_tests import SOURCE_ROOT
from teatree.quality.brief_constraints import ConstraintViolation, check_constraints, extract_constraints
from teatree.quality.changed_set import ChangedSet, ChangedSetError, changed_paths, classify
from teatree.quality.mutation_plugins import doctest_collectable, doctest_ignore
from teatree.quality.pytest_resource_contract import PARENT_SLOTS_AND_OPTIONS, nested_pytest_env
from teatree.quality.regression_scan import AstGrepUnavailableError, NoBlockingRulesError, scan_findings
from teatree.utils import git
from teatree.utils.django_db.runner import runner_prefix
from teatree.utils.env import environ
from teatree.utils.exit_status import SIGNAL_STATUS, exit_status
from teatree.utils.git_containment.checkout_content import refuse_checkout_content
from teatree.utils.run import CommandFailedError, run_allowed_to_fail

# The whole-tree doctest target — the FULL branch's ``--doctest-modules`` argument,
# byte-identical to the earlier hook's ``--doctest-modules src/teatree``.
WHOLE_TREE_DOCTEST = Path(SOURCE_ROOT, "teatree")


# pytest's EXIT_NOTESTSCOLLECTED. A doctest target with no ``>>>`` example collects
# nothing and pytest exits 5 — teatree is near-zero-comments, so most modules have
# no doctests. That is NOT a doctest failure (only exit 1 is); the gate must pass.
_PYTEST_NO_TESTS_COLLECTED = 5

# Enough of a failing sweep's tail to name the offending module and its error, short
# enough that the gate's verdict stays readable.
DOCTEST_FAILURE_TAIL_LINES = 40

_SHELL_EXIT_CODE_LIMIT = 256


@dataclass(frozen=True)
class PushGatePlan:
    """A resolved push-gate decision: whole-tree FULL, or the scoped file lists.

    ``doctest_targets`` are the ``--doctest-modules`` arguments — ``(src/teatree,)``
    when FULL, else the changed src modules. ``astgrep_scope`` is ``None`` for the
    whole-tree scan (the CI-identical path) or the tuple of scoped src+test files.
    """

    is_full: bool
    reason: str
    doctest_targets: tuple[Path, ...]
    astgrep_scope: tuple[Path, ...] | None

    def report(self) -> str:
        if self.is_full:
            return f"push-gate: FULL — {self.reason}"
        return (
            f"push-gate: SCOPED — {len(self.doctest_targets)} doctest module(s), "
            f"{len(self.astgrep_scope or ())} ast-grep file(s) of the diff; full-run triggers: none"
        )


@dataclass(frozen=True)
class DoctestOutcome:
    """What the ``--doctest-modules`` sweep did — verdict, exit code, and its own output.

     The gate reports the sweep to a human, so the run's own words have to survive it:
    a bare ``ok`` reduces a real collection error to an exit code the
     operator cannot tell from an environmental flake.
    """

    ok: bool
    returncode: int
    output: str
    summary: str = ""


@dataclass(frozen=True)
class PushGateResult:
    ok: bool
    doctest_ok: bool
    astgrep_findings: tuple[dict, ...]
    astgrep_deferred: bool
    notes: tuple[str, ...]
    exit_code: int
    astgrep_rules_present: bool = True

    no_doctests_collected: bool = False

    def _astgrep_status(self) -> str:
        if not self.astgrep_rules_present:
            return "NO_RULES"
        if self.astgrep_findings:
            return "FAILED"
        if self.astgrep_deferred:
            return "DEFERRED"
        return "CLEAN"

    @property
    def status(self) -> str:
        """Combined gate status for callers that inspect the entire run."""
        if self.astgrep_rules_present and not self.ok:
            return "FAILED"
        return self._astgrep_status()

    def stage_lines(self, plan: PushGatePlan) -> tuple[str, str]:
        """Report each stage independently. A completed pytest process can have skipped every example."""
        scan = self._astgrep_status()
        if scan == "CLEAN" and plan.astgrep_scope == ():
            scan = "NO_TARGETS"
        if not self.doctest_ok:
            doctest = "FAILED"
        elif not plan.doctest_targets:
            doctest = "NO_TARGETS"
        elif self.no_doctests_collected:
            doctest = "NO_TESTS"
        else:
            doctest = "COMPLETED"
        return f"doctest: {doctest}", f"ast-grep: {scan}"


def _full_plan(reason: str) -> PushGatePlan:
    return PushGatePlan(
        is_full=True,
        reason=reason,
        doctest_targets=(WHOLE_TREE_DOCTEST,),
        astgrep_scope=None,
    )


def plan_push_gate(changed: ChangedSet) -> PushGatePlan:
    """Scope a provably local diff and run FULL on every classifier trigger."""
    trigger = classify(changed)
    if trigger.full:
        return _full_plan(trigger.reason)
    scope = tuple(sorted(set(trigger.scoped_src) | set(trigger.scoped_tests)))
    return PushGatePlan(
        is_full=False,
        reason=trigger.reason,
        doctest_targets=doctest_collectable(trigger.scoped_src, SOURCE_ROOT),
        astgrep_scope=scope,
    )


def resolve_plan(base_ref: str, *, cwd: Path | None = None) -> PushGatePlan:
    """Gather the changed set and plan it, forcing FULL when the diff can't be computed.

    A dirty/shallow merge-base (``ChangedSetError``) is R7: a gate that cannot
    compute its selection runs the whole tree, never skips-as-pass.
    """
    try:
        changed = changed_paths(base_ref=base_ref, cwd=cwd)
    except ChangedSetError as exc:
        return _full_plan(f"could not compute the changed set ({exc}) — FULL (fail-safe)")
    return plan_push_gate(changed)


def pytest_prefix(repo_root: Path) -> list[str]:
    """The pytest command prefix that runs from *repo_root*'s own environment.

     ``sys.executable`` was WRONG here: ``t3``'s own interpreter need not carry pytest,
     so the gate exit-1'd on every diff. Routing through :func:`runner_prefix` runs *repo_root*'s interpreter
     (which carries pytest) and keeps the pipenv-vs-uv detection in its one chokepoint,
    never a hand-rolled second ``uv run python`` prefix here.
    """
    refuse_checkout_content(f"the tests of {repo_root}")
    return [*runner_prefix(repo_root), "-m", "pytest"]


def sweep_env() -> dict[str, str]:
    """This process's environment without the state of the run it belongs to, the settings module first of all.

    The gate reads its own feature flag through the sanctioned ``django.setup()`` entry point, whose ``setdefault``
    leaves ``DJANGO_SETTINGS_MODULE`` in ``os.environ``; dropping it hands the choice back to the ini.
    """
    return nested_pytest_env(keep=PARENT_SLOTS_AND_OPTIONS)


def sweep_argv(repo_root: Path, targets: Sequence[Path]) -> list[str]:
    """The sweep's argv — the one list :func:`_run_doctests` runs and ``--emit-cmd`` prints."""
    targets_and_ignore = [*(str(target) for target in targets), doctest_ignore(SOURCE_ROOT)]
    return [*pytest_prefix(repo_root), "--no-header", "-q", "--doctest-modules", *targets_and_ignore]


def sweep_command(repo_root: Path, targets: Sequence[Path]) -> list[str]:
    """:func:`sweep_argv` with :func:`sweep_env`'s strip made visible, for pasting into a shell.

    ``--emit-cmd`` exists so the operator can re-run a failing sweep by hand, so it
    has to carry the strip too — otherwise the reproduction diverges from the run it
    claims to reproduce, in exactly the direction that manufactures a phantom failure.
    """
    unset = (f"-u{name}" for name in sorted(environ().keys() - sweep_env().keys()))
    return ["env", *unset, *sweep_argv(repo_root, targets)]


def _run_doctests(targets: Sequence[Path], repo_root: Path) -> DoctestOutcome:
    if not targets:
        return DoctestOutcome(ok=True, returncode=0, output="")
    result = run_allowed_to_fail(sweep_argv(repo_root, targets), expected_codes=None, cwd=repo_root, env=sweep_env())
    streams = [stream for stream in (result.stdout, result.stderr) if stream]
    return DoctestOutcome(
        ok=result.returncode in {0, _PYTEST_NO_TESTS_COLLECTED},
        returncode=result.returncode,
        output="\n".join(stream.rstrip("\n") for stream in streams),
        summary=result.stdout.rstrip().rpartition("\n")[2],
    )


def _sweep_failure_note(sweep: DoctestOutcome, targets: Sequence[Path]) -> str:
    """Say what the sweep did, so an exit 1 is never mistaken for an environmental flake.

    A gate that fails with no diagnostic is worse than no gate: it is unactionable,
    indistinguishable from a flake, and it teaches its users to bypass it.
    """
    scope = " ".join(str(target) for target in targets)
    tail = sweep.output.rstrip().splitlines()[-DOCTEST_FAILURE_TAIL_LINES:]
    detail = f"Its last {len(tail)} output line(s):\n" + "\n".join(tail) if tail else "It printed nothing."
    return f"FAILED: the doctest sweep over {scope} exited {sweep.returncode}. {detail}"


def _gate_exit_code(sweep: DoctestOutcome) -> int:
    if sweep.returncode < 0:
        return exit_status(sweep.returncode)
    if SIGNAL_STATUS < sweep.returncode < _SHELL_EXIT_CODE_LIMIT:
        return sweep.returncode
    return 1


def run_push_gate(
    plan: PushGatePlan,
    *,
    repo_root: Path,
    doctest_runner: Callable[[Sequence[Path], Path], DoctestOutcome] = _run_doctests,
    astgrep_scanner: Callable[..., list[dict]] = scan_findings,
) -> PushGateResult:
    """Execute the two engines behind *plan* and report the combined verdict.

    A doctest failure or any ast-grep finding fails the gate. A missing ast-grep
    engine is DEFERRED (loud note, ``ok`` unaffected) so the push is never wedged —
    CI's whole-tree scan is the guarantor (R7 never-lockout).
    """
    notes: list[str] = [plan.report(), f"reason: {plan.reason}"]
    sweep = doctest_runner(plan.doctest_targets, repo_root)
    if not sweep.ok:
        notes.append(_sweep_failure_note(sweep, plan.doctest_targets))
    elif sweep.summary:
        notes.append(f"pytest: {sweep.summary}")

    findings: list[dict] = []
    deferred = False
    missing_rules = False
    blocking_dir = repo_root / ".ast-grep" / "blocking"
    try:
        findings = astgrep_scanner(blocking_dir, root=repo_root, paths=plan.astgrep_scope)
    except NoBlockingRulesError as exc:
        missing_rules = True
        notes.append(f"FAILED: no blocking rules declared ({exc}).")
    except AstGrepUnavailableError as exc:
        deferred = True
        findings = list(exc.findings)
        notes.append(f"NOTICE: {exc}. CI will retry the incomplete regression scan over the whole tree.")

    ok = sweep.ok and not findings and not missing_rules
    return PushGateResult(
        ok=ok,
        doctest_ok=sweep.ok,
        astgrep_findings=tuple(findings),
        astgrep_deferred=deferred,
        notes=tuple(notes),
        exit_code=0 if ok else _gate_exit_code(sweep),
        astgrep_rules_present=not missing_rules,
        no_doctests_collected=sweep.returncode == _PYTEST_NO_TESTS_COLLECTED,
    )


def run_brief_constraints(
    repo_root: Path, *, base_ref: str, brief: str, own_issue_number: str = ""
) -> tuple[ConstraintViolation, ...]:
    constraints = extract_constraints(brief, own_issue_number=own_issue_number)
    if not constraints:
        return ()
    changed = changed_paths(base_ref, cwd=repo_root)
    if not any(item.kind in {"no_setting", "no_public_name"} or item.allow_frozen_seed for item in constraints):
        return check_constraints(constraints, changed, before={}, after={})
    base = git.merge_base(str(repo_root), base_ref)
    before: dict[str, str] = {}
    after: dict[str, str] = {}
    root = repo_root.resolve()
    for entry in changed.entries:
        path = entry.path
        if not path.startswith("src/teatree/") or not path.endswith(".py"):
            continue
        if entry.status == "A":
            before[path] = ""
        else:
            try:
                before[path] = git.run_strict(repo=str(repo_root), args=["show", f"{base}:{entry.old_path or path}"])
            except (OSError, CommandFailedError):
                continue
        current = (repo_root / path).resolve()
        if not current.is_relative_to(root):
            continue
        if entry.status == "D":
            after[path] = ""
        else:
            try:
                after[path] = current.read_text(encoding="utf-8")
            except OSError:
                continue
    return check_constraints(constraints, changed, before=before, after=after)
