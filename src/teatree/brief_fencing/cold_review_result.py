import re
from collections.abc import Mapping

from teatree.brief_fencing.untrusted_text import fence, neutralise
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Task

COLD_REVIEW_PHASES = VERDICT_REVIEW_PHASES | {"critic_reviewing"}
MAX_NAME_CHARS = 300
_SHA = re.compile(r"^[0-9a-f]{7,64}$")
_ACTIONS = frozenset({"created", "modified", "deleted"})


def is_cold_review(phase: str) -> bool:
    return normalize_phase(phase) in COLD_REVIEW_PHASES


def _name(value: object) -> str:
    return neutralise(str(value)).replace("\n", " ")[:MAX_NAME_CHARS]


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _entries(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def structured_result(result: object) -> Mapping[str, object]:
    if not isinstance(result, dict):
        return {}
    files = [
        {"path": _name(entry["path"]), "action": entry["action"] if entry.get("action") in _ACTIONS else "modified"}
        for entry in _entries(result.get("files_modified"))
        if isinstance(entry, dict) and entry.get("path")
    ]
    tests = [
        {"name": _name(entry["name"]), "passed": entry.get("passed") is True}
        for entry in _entries(result.get("tests_run"))
        if isinstance(entry, dict) and entry.get("name")
    ]
    sha = result.get("base_sha")
    kept: Mapping[str, object] = {
        "files_modified": files,
        "tests_run": tests,
        "tests_passed": _count(result.get("tests_passed")),
        "tests_failed": _count(result.get("tests_failed")),
        "base_sha": sha if isinstance(sha, str) and _SHA.match(sha) else None,
    }
    return {key: value for key, value in kept.items() if value not in (None, [])}


def _fenced_test_names(result: Mapping[str, object]) -> Mapping[str, object]:
    tests = result.get("tests_run")
    if not isinstance(tests, list):
        return result
    return {**result, "tests_run": [{**test, "name": fence("maker test name", test["name"])} for test in tests]}


def cold_review_handoff(task: Task, payload: Mapping[str, object]) -> Mapping[str, object]:
    if not is_cold_review(task.phase):
        return dict(payload)
    result = _fenced_test_names(structured_result(payload["result"]))
    return {**payload, "result": result, "result_artifact_path": "", "artifact_path": ""}
