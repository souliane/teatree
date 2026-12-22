"""Checks a live-control proof matrix and reports every problem found instead of stopping at the first."""

import ast
import re
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path

CLASSES = frozenset({"real_provider", "integration", "mock", "not_run"})
STATUSES = frozenset({"pass", "partial", "gap", "not_run"})
ASSERTIONS = frozenset({"nonce_and_typed", "or_inbox", "typed_only"})
EXITS = frozenset({"clean", "failed"})
ROW_KEYS = ("id", "cells", "node", "class", "receipt_assertion", "status", "scope")
REAL_PROVIDER_FIELDS = (
    "tested_head",
    "venue",
    "receipt",
    "nonce_observed",
    "request_index",
    "request_count",
    "spend_usd",
    "exit",
    "cleanup",
)
CONTROL_CATEGORIES = frozenset({"routing", "binding", "admission", "follow_up", "cleanup"})
DISABLES = frozenset({"returns_none", "empty"})
LABELLED_ROWS = {
    "restart_temporary_broker": "temporary-broker restart",
    "permission_denial_patched_ancestry": "patched ancestry",
}
REQUIRED_GAP_ROWS = ("gap_real_process_ancestry", "gap_container_recreation")
PINNED_REQUIRED_CELLS = frozenset(
    {
        "claude_sdk/send/coding/accepted_current_turn",
        "claude_sdk/receive/coding/accepted_current_turn",
        "pydantic_ai/send/coding/accepted_inbox_read",
        "pydantic_ai/receive/coding/accepted_current_turn",
        "claude_sdk/send_receive/planning/accepted_current_turn",
        "claude_sdk/send_receive/reviewing/accepted_current_turn",
        "claude_sdk/send_receive/critic_reviewing/accepted_current_turn",
        "attended_claude/send/attended/accepted_inbox_read",
        "attended_claude/receive/attended/accepted_inbox_read",
        "claude_sdk/steer/coding/accepted_current_turn",
        "pydantic_ai/steer/coding/accepted_current_turn",
        "controller/steer/any/rejected:turn_ended",
        "controller/steer/any/rejected:too_large",
        "controller/steer/any/unknown_delivery",
        "controller/steer/any/rejected:stale_command",
        "controller/steer/any/offline",
        "claude_sdk/follow_up/coding/accepted_new_turn",
        "pydantic_ai/follow_up/coding/accepted_new_turn",
        "controller/follow_up/any/offline",
        "claude_sdk/pause_resume/coding/paused",
        "controller/pause_resume/any/rejected:turn_ended",
        "pydantic_ai/pause_resume/coding/paused",
        "claude_sdk/escalate/coding/completed",
        "pydantic_ai/escalate/coding/completed",
        "claude_sdk/slack_thread/coding/accepted_current_turn",
        "pydantic_ai/slack_thread/coding/accepted_current_turn",
        "controller/send/any/rejected:session_closed",
        "controller/send/any/accepted_inbox_read",
        "controller/restart/any/rejected:session_closed",
        "controller/ancestry/any/rejected:permission_denied",
        "controller/container_recreation/any/offline",
        "claude_sdk/compaction/coding/completed",
        "pydantic_ai/compaction/coding/completed",
    }
)
PYDANTIC_PENDING = "not run here: pending the coordinator run"
_FULL_HEAD = re.compile(r"[0-9a-f]{40}")
_ROW_ID = re.compile(r"[a-z][a-z0-9_]*")
_TOKEN_SHAPES = (
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{10,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\."),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"(?i)\b(?:token|secret|password|api[_-]?key)\s*[=:]\s*\S{8,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
_LONG_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")
_LONG_BASE64 = re.compile(r"[A-Za-z0-9+/_-]{40,}={0,2}")
_PRIVATE_PATH = re.compile(r"(?:/home/|/Users/|/root/|/run/|/var/lib/|/etc/|~/)")


def load_matrix(path: Path) -> dict[str, object]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def secret_shape(value: str, field: str) -> str | None:
    text = value.replace("\\n", "\n").replace("\\t", "\t").replace("\\r", "\r")
    for shape in _TOKEN_SHAPES:
        if shape.search(text):
            return "a credential shape"
    for run in _LONG_HEX.finditer(text):
        if not (field == "tested_head" and _FULL_HEAD.fullmatch(run.group())):
            return "a long hex run"
    for run in _LONG_BASE64.finditer(text):
        token = run.group()
        if any(c.isupper() for c in token) and any(c.islower() for c in token) and any(c.isdigit() for c in token):
            return "a long base64 run"
    if _PRIVATE_PATH.search(text):
        return "a private path"
    return None


def missing_baseline_ids(matrix: Mapping[str, object], pinned: frozenset[str]) -> list[str]:
    baseline = {str(row["id"]) for row in rows_of(matrix) if row.get("baseline") is True}
    return sorted(pinned - baseline)


def target_nodes(control: Mapping[str, object]) -> list[str]:
    targets = control.get("targets", [])
    return [str(target) for target in targets] if isinstance(targets, list) else []


def rows_of(matrix: Mapping[str, object]) -> list[dict[str, object]]:
    rows = matrix.get("row", [])
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def cells_of(row: Mapping[str, object]) -> list[str]:
    cells = row.get("cells", [])
    return [cell for cell in cells if isinstance(cell, str)] if isinstance(cells, list) else []


def required_cells_of(matrix: Mapping[str, object]) -> set[str]:
    required = matrix.get("required", {})
    cells = required.get("cells", []) if isinstance(required, dict) else []
    return {cell for cell in cells if isinstance(cell, str)}


def controls_of(matrix: Mapping[str, object]) -> list[dict[str, object]]:
    controls = matrix.get("negative_control", [])
    return [control for control in controls if isinstance(control, dict)] if isinstance(controls, list) else []


def _located_strings(value: object, location: str, field: str) -> Iterator[tuple[str, str, str]]:
    if isinstance(value, str):
        yield location, field, value
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _located_strings(item, f"{location}[{index}]", field)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _located_strings(item, f"{location}.{key}" if location else str(key), str(key))


class ProofMatrixCheck:
    def __init__(self, matrix: Mapping[str, object], repo: Path) -> None:
        self._matrix = matrix
        self._repo = repo
        self._defined: dict[Path, set[str]] = {}

    def problems(self) -> list[str]:
        found: list[str] = []
        required = required_cells_of(self._matrix)
        rows = rows_of(self._matrix)
        if not required:
            found.append("the matrix has no [required] cells")
        found.extend(
            f"pinned required cell {cell} is missing from [required]"
            for cell in sorted(PINNED_REQUIRED_CELLS - required)
        )
        found.extend(self._duplicate_ids(rows))
        for row in rows:
            found.extend(self._row_problems(row, required))
        found.extend(self._uncovered_cells(rows, required))
        found.extend(self._labels_and_gaps(rows))
        found.extend(self._control_problems())
        found.extend(self._secret_problems())
        return found

    @staticmethod
    def _duplicate_ids(rows: list[dict[str, object]]) -> list[str]:
        seen: set[str] = set()
        found: list[str] = []
        for row in rows:
            row_id = str(row.get("id", ""))
            if row_id in seen:
                found.append(f"row id {row_id} is used twice")
            seen.add(row_id)
        return found

    def _row_problems(self, row: dict[str, object], required: set[str]) -> list[str]:
        row_id = str(row.get("id", "<no id>"))
        missing = [key for key in ROW_KEYS if key not in row]
        if missing:
            return [f"row {row_id} lacks {', '.join(missing)}"]
        found = self._vocabulary_problems(row_id, row)
        found.extend(self._cell_problems(row_id, row, required))
        found.extend(self._node_problems(row_id, row))
        found.extend(self._claim_problems(row_id, row))
        if row["class"] == "real_provider":
            found.extend(self._real_provider_problems(row_id, row))
        return found

    @staticmethod
    def _vocabulary_problems(row_id: str, row: dict[str, object]) -> list[str]:
        found: list[str] = []
        if not _ROW_ID.fullmatch(row_id):
            found.append(f"row id {row_id} is not lower snake case")
        for key, allowed in (("class", CLASSES), ("status", STATUSES), ("receipt_assertion", ASSERTIONS)):
            if row[key] not in allowed:
                found.append(f"row {row_id} has {key} {row[key]!r}, expected one of {sorted(allowed)}")
        return found

    @staticmethod
    def _cell_problems(row_id: str, row: dict[str, object], required: set[str]) -> list[str]:
        cells = row["cells"]
        if not isinstance(cells, list) or not cells:
            return [f"row {row_id} names no cells"]
        return [f"row {row_id} names {cell!r}, which is not a required cell" for cell in cells if cell not in required]

    def _node_problems(self, row_id: str, row: dict[str, object]) -> list[str]:
        node = str(row["node"])
        if not node:
            return (
                [] if row["status"] in {"gap", "not_run"} else [f"row {row_id} has no node but status {row['status']}"]
            )
        return [] if self.node_defined(node) else [f"row {row_id} points at {node}, which no file defines"]

    @staticmethod
    def _claim_problems(row_id: str, row: dict[str, object]) -> list[str]:
        found: list[str] = []
        if row["status"] == "pass":
            if row["class"] == "not_run":
                found.append(f"row {row_id} is pass but class not_run")
            if row["receipt_assertion"] != "nonce_and_typed":
                found.append(f"row {row_id} is pass but asserts {row['receipt_assertion']}, not nonce_and_typed")
            if row.get("exit") != "clean":
                found.append(f"row {row_id} is pass but its exit is {row.get('exit')!r}, not clean")
        if row["class"] == "not_run" and row["status"] not in {"gap", "not_run"}:
            found.append(f"row {row_id} is class not_run but status {row['status']}")
        if row["status"] in {"gap", "not_run"} and not str(row.get("reason", "")).strip():
            found.append(f"row {row_id} is {row['status']} without a reason")
        if row_id.startswith("pydantic_live") and row["class"] == "not_run" and row.get("reason") != PYDANTIC_PENDING:
            found.append(f"row {row_id} must read exactly {PYDANTIC_PENDING!r} until the coordinator run")
        return found

    @staticmethod
    def _real_provider_problems(row_id: str, row: dict[str, object]) -> list[str]:
        found = [f"row {row_id} is real_provider without {key}" for key in REAL_PROVIDER_FIELDS if key not in row]
        head = row.get("tested_head")
        if "tested_head" in row and not (isinstance(head, str) and _FULL_HEAD.fullmatch(head)):
            found.append(f"row {row_id} tested_head is not a full lowercase 40-hex commit")
        spend = row.get("spend_usd")
        if "spend_usd" in row and not (
            spend == "unknown" or (isinstance(spend, (int, float)) and not isinstance(spend, bool))
        ):
            found.append(f"row {row_id} spend_usd is neither a number nor 'unknown'")
        if row["status"] == "pass" and row.get("nonce_observed") is not True:
            found.append(f"row {row_id} is pass but nonce_observed is not true")
        found.extend(
            f"row {row_id} {key} is not an integer"
            for key in ("request_index", "request_count")
            if key in row and (not isinstance(row[key], int) or isinstance(row[key], bool))
        )
        if row.get("exit") not in EXITS:
            found.append(f"row {row_id} exit is not one of {sorted(EXITS)}")
        return found

    @staticmethod
    def _uncovered_cells(rows: list[dict[str, object]], required: set[str]) -> list[str]:
        covered = {cell for row in rows for cell in cells_of(row)}
        return [f"required cell {cell} has no row" for cell in sorted(required - covered)]

    @staticmethod
    def _labels_and_gaps(rows: list[dict[str, object]]) -> list[str]:
        by_id = {str(row.get("id")): row for row in rows}
        found = [
            f"row {row_id} must keep the label {label!r}"
            for row_id, label in LABELLED_ROWS.items()
            if row_id not in by_id or by_id[row_id].get("label") != label
        ]
        found.extend(
            f"gap row {row_id} is missing or not status gap"
            for row_id in REQUIRED_GAP_ROWS
            if row_id not in by_id or by_id[row_id].get("status") != "gap"
        )
        return found

    def _control_problems(self) -> list[str]:
        controls = controls_of(self._matrix)
        found: list[str] = []
        categories = {control.get("category") for control in controls}
        found.extend(f"no negative control for {name}" for name in sorted(CONTROL_CATEGORIES - categories))
        for control in controls:
            name = str(control.get("id", "<no id>"))
            if control.get("category") not in CONTROL_CATEGORIES:
                found.append(f"negative control {name} has an unknown category")
            if control.get("disable") not in DISABLES:
                found.append(f"negative control {name} has an unknown disable {control.get('disable')!r}")
            if not self.seam_defined(str(control.get("seam", ""))):
                found.append(f"negative control {name} names seam {control.get('seam')!r}, which no source defines")
            targets = control.get("targets", [])
            if not isinstance(targets, list) or not targets:
                found.append(f"negative control {name} names no target node")
                continue
            found.extend(
                f"negative control {name} targets {target}, which no file defines"
                for target in targets
                if not self.node_defined(str(target))
            )
        return found

    def _secret_problems(self) -> list[str]:
        return [
            f"{location} holds {shape}"
            for location, field, text in _located_strings(self._matrix, "", "")
            if (shape := secret_shape(text, field))
        ]

    def node_defined(self, node: str) -> bool:
        path, _, qualified = node.partition("::")
        names = tuple(qualified.split("::"))
        if not qualified or not path.endswith(".py") or not names[-1].startswith("test_"):
            return False
        return self._defines(self._repo / path, names)

    def seam_defined(self, seam: str) -> bool:
        parts = seam.split(".")
        for split in range(len(parts) - 1, 0, -1):
            relative = self._repo / "src" / Path(*parts[:split])
            for candidate in (relative.with_suffix(".py"), relative / "__init__.py"):
                if candidate.is_file():
                    return self._defines(candidate, tuple(parts[split:]))
        return False

    def _defines(self, source: Path, qualified: tuple[str, ...]) -> bool:
        if not source.is_file():
            return False
        if source not in self._defined:
            tree = ast.parse(source.read_text(encoding="utf-8"))
            self._defined[source] = set(_definitions(tree.body, ()))
        return "::".join(qualified) in self._defined[source]


def _definitions(body: list[ast.stmt], prefix: tuple[str, ...]) -> list[str]:
    names: list[str] = []
    for statement in body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.append("::".join((*prefix, statement.name)))
        elif isinstance(statement, ast.ClassDef):
            names.append("::".join((*prefix, statement.name)))
            names.extend(_definitions(statement.body, (*prefix, statement.name)))
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
            names.append("::".join((*prefix, statement.target.id)))
        elif isinstance(statement, ast.Assign):
            names.extend(
                "::".join((*prefix, target.id)) for target in statement.targets if isinstance(target, ast.Name)
            )
    return names
