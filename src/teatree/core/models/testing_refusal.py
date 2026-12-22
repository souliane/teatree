"""What a testing result that proves no passing run lacks, and the words of its refusal.

The judge is :func:`teatree.core.models.task_testing_gate.refused_testing_result`; this module only names
the gaps and words the refusal. The refusal is a recording refusal, so the task that earned it is corrected
where it stands (its open session, then the sweep's one corrective reopen) and no second testing task is created.
"""

from collections.abc import Mapping

from teatree.core.modelkit.task_failure_taxonomy import RECORDING_REFUSED_PREFIX

#: Classified as ``recording_refused``, whose recovery row is the bounded correction.
REFUSAL_PREFIX = f"{RECORDING_REFUSED_PREFIX}: the testing result records no passing run"
_NAMES_SHOWN = 8


def positive_count(value: object) -> bool:
    """A test count above zero; a boolean is a verdict, not a count."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def gaps_in_testing_result(result: Mapping[str, object]) -> list[str]:
    """What *result* lacks to prove a passing run with no failure; empty when it proves one."""
    raw_runs = result.get("tests_run") or []
    passed, failed = result.get("tests_passed"), result.get("tests_failed")
    gaps: list[str] = []
    runs: list[object] = []
    if isinstance(raw_runs, list):
        runs = raw_runs
    else:
        gaps.append(f"tests_run is {_shape(raw_runs)}, where only a list of {{name, passed}} entries counts")
    if not gaps and not runs and not positive_count(passed):
        gaps.append("no entry in tests_run and no positive tests_passed count")
    unpassed = [_run_name(run) for run in runs if not (isinstance(run, dict) and run.get("passed") is True)]
    if unpassed:
        shown = "; ".join(unpassed[:_NAMES_SHOWN]) + ("; …" if len(unpassed) > _NAMES_SHOWN else "")
        gaps.append(f"{len(unpassed)} tests_run entries are not passed: true ({shown})")
    if positive_count(failed):
        gaps.append(f"tests_failed is {failed}, where only 0 or no value lets the ticket advance")
    return gaps


def refusal_text(gaps: list[str]) -> str:
    """The refusal a testing result with *gaps* earns: what it lacks and what a result that advances records."""
    listed = "\n".join(f"- {gap}" for gap in gaps)
    return (
        f"{REFUSAL_PREFIX}, so the ticket stays coded.\n"
        f"What the result lacks:\n{listed}\n"
        "Record each run of this change in tests_run as {name, passed: true|false}, and tests_passed and "
        "tests_failed as integer counts. The ticket advances only on a result with a passing run and no "
        "failed run or count, unless each failure is a named unit-test command a green verify-gates receipt covers "
        "at the tested head. Fix a failure this change causes on the branch before you record the result. "
        "A test that fails the same way on the base branch stays in tests_run as passed: false: run the same "
        "command at the merge base, record how it ended there as merge_base_passed and the commit as "
        "tested_heads.merge_base, and it goes to the reviewer. "
        "A test of this change that this slot cannot run stays in tests_run as passed: false. A browser "
        "spec this slot cannot run also carries a failure_kind of capability_missing. On a ticket whose change shows "
        "in the application it does not block testing, and the e2e task runs it."
    )


def _run_name(run: object) -> str:
    name = run.get("name") if isinstance(run, dict) else None
    return str(name) if name else repr(run)[:80]


def _shape(value: object) -> str:
    if isinstance(value, list):
        return f"a list of {len(value)} entries"
    return repr(value) if isinstance(value, int) else f"a {type(value).__name__}"
