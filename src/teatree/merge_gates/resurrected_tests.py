"""Tests a merge brought back: present at the head, removed on the target by a commit the branch already contains."""

import logging
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from teatree.merge_gates.delta_carryover import is_test_path, test_names
from teatree.merge_gates.merge_gates import GateState
from teatree.utils.env import environ
from teatree.utils.forge import GIT_TOKEN_USERNAMES
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import TimeoutExpired, run_allowed_to_fail

logger = logging.getLogger(__name__)

_FETCH_SECONDS = 60
_TIMED_OUT = 124
_DEFINED_TEST = re.compile(r"def (test_\w+)\(")
FETCH_TOKEN_SETTING = "FACTORY_FETCH_TOKEN"  # noqa: S105 — the variable's NAME, not a token
_CREDENTIAL_HELPER = (
    f'!f() {{ test "$1" = get && printf "username={GIT_TOKEN_USERNAMES["gitlab"]}\\npassword=%s\\n" '
    f'"${FETCH_TOKEN_SETTING}"; }}; f'
)


@dataclass(frozen=True, slots=True)
class Resurrection:
    state: GateState
    detail: str
    tests: tuple[str, ...] = ()


def _authenticated_by(token: str) -> dict[str, str] | None:
    if not token:
        return None
    return {
        **environ(),
        "GIT_TERMINAL_PROMPT": "0",
        FETCH_TOKEN_SETTING: token,
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "credential.helper",
        "GIT_CONFIG_VALUE_1": _CREDENTIAL_HELPER,
    }


def _git(clone: Path, *args: str, env: dict[str, str] | None = None) -> tuple[int, str]:
    try:
        done = run_allowed_to_fail(
            ["git", "-C", str(clone), *args], expected_codes=None, env=env, timeout=_FETCH_SECONDS
        )
    except TimeoutExpired:
        return _TIMED_OUT, f"timed out after {_FETCH_SECONDS}s"
    return done.returncode, done.stdout.strip() or done.stderr.strip()


def _fork_point(clone: Path, target: str, head: str) -> str:
    """The commit the branch left the target at: the parent of its oldest first-parent commit the target lacks."""
    _, listed = _git(clone, "rev-list", "--first-parent", head, "--not", target)
    oldest = listed.splitlines()[-1] if listed else ""
    return _git(clone, "rev-parse", f"{oldest}^1")[1] if oldest else ""


@dataclass(frozen=True, slots=True)
class _Lineage:
    clone: Path
    fork: str
    target: str
    head: str

    def removed_and_merged(self, name: str, path: str) -> bool:
        _, touchers = _git(
            self.clone, "log", "--format=%H", f"{self.fork}..{self.target}", f"-Sdef {name}(", "--", path
        )
        return any(
            _git(self.clone, "merge-base", "--is-ancestor", commit, self.head)[0] == 0
            and self._removes(commit, name, path)
            for commit in touchers.split()
        )

    def _removes(self, commit: str, name: str, path: str) -> bool:
        before = _definitions(_git(self.clone, "show", f"{commit}^:{path}")[1])
        return before[name] > _definitions(_git(self.clone, "show", f"{commit}:{path}")[1])[name]


def _definitions(source: str) -> Counter[str]:
    return Counter(_DEFINED_TEST.findall(source))


def _source_at(clone: Path, ref: str, path: str) -> str:
    code, source = _git(clone, "show", f"{ref}:{path}")
    return source if code == 0 else ""


def _back(at_head: str, at_target: str) -> tuple[set[str], bool]:
    """The test names the head has over the target, and whether both sides parsed; else by definition text."""
    try:
        return test_names(at_head) - test_names(at_target), True
    except SyntaxError:
        return set(_definitions(at_head) - _definitions(at_target)), False


def resurrected_tests(clone: Path, target: str, head: str) -> Resurrection:
    met = Resurrection(GateState.MET, f"no test the target removed is back at {head[:8]}")
    if not (fork := _fork_point(clone, target, head)):
        return met
    lineage = _Lineage(clone, fork, target, head)
    changed = _git(clone, "diff", "--name-only", fork, head)[1].splitlines()
    found: list[str] = []
    unparsed: list[str] = []
    for path in filter(is_test_path, changed):
        back, parsed = _back(_source_at(clone, head, path), _source_at(clone, target, path))
        unparsed += [] if parsed else [path]
        found += [
            f"{path}::{name}" for name in sorted(back) if lineage.removed_and_merged(name.rpartition(".")[2], path)
        ]
    if found:
        return Resurrection(
            GateState.MISSING, f"{len(found)} test(s) the target removed are back: {', '.join(found)}", tuple(found)
        )
    if unparsed:
        return Resurrection(GateState.UNCHECKED, f"{', '.join(unparsed)} at {head[:8]} does not parse")
    return met


def _workspace() -> Path:
    return Path(os.environ.get("T3_WORKSPACE_DIR", Path.home() / "workspace"))


def check_resurrected(
    ref: PrRef, *, target_branch: str, head: str, workspace: Path | None = None, token: str = ""
) -> Resurrection:
    """Never raises: a clone or fetch that cannot answer is UNCHECKED with its reason, never an empty pass."""
    clone = (workspace or _workspace()) / ref.slug.rpartition("/")[2]
    if not (clone / ".git").exists():
        return Resurrection(GateState.UNCHECKED, f"there is no local clone at {clone}")
    code, said = _git(
        clone,
        "fetch",
        "--quiet",
        "origin",
        f"+refs/heads/{target_branch}:refs/remotes/origin/{target_branch}",
        f"+refs/merge-requests/{ref.pr_id}/head:refs/t3/merge-requests/{ref.pr_id}",
        env=_authenticated_by(token),
    )
    if code != 0:
        return Resurrection(GateState.UNCHECKED, f"git fetch failed: {said.splitlines()[0] if said else code}")
    if _git(clone, "cat-file", "-e", f"{head}^{{commit}}")[0] != 0:
        return Resurrection(GateState.UNCHECKED, f"the clone does not hold {head[:8]} after the fetch")
    return resurrected_tests(clone, f"refs/remotes/origin/{target_branch}", head)
