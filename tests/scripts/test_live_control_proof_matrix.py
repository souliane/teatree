"""The live-control proof matrix is data a validator can refuse: each bad matrix below must be rejected, the shipped one must not."""

import copy
from collections.abc import Callable
from pathlib import Path

import pytest

from tests._live_control_proof_matrix_kit import (
    PYDANTIC_PENDING,
    REAL_PROVIDER_FIELDS,
    ProofMatrixCheck,
    cells_of,
    controls_of,
    load_matrix,
    missing_baseline_ids,
    required_cells_of,
    rows_of,
    secret_shape,
)

REPO = Path(__file__).resolve().parents[2]
MATRIX_PATH = REPO / "tests" / "fixtures" / "moved" / "live-control" / "proof-matrix.toml"
BASELINE_IDS = frozenset(
    {
        "pairing_claude_to_claude",
        "phase_planning_mailbox",
        "phase_reviewing_mailbox",
        "phase_critic_reviewing_mailbox",
        "attended_claude_plugin_server",
        "attended_claude_interactive",
        "pydantic_live_sender",
        "pydantic_live_receive",
        "pydantic_live_pause_resume",
        "pydantic_live_follow_up",
        "pydantic_live_compaction",
    }
)
_REAL_ROW: dict[str, object] = {
    "id": "probe_real",
    "cells": ["claude_sdk/steer/coding/accepted_current_turn"],
    "node": "tests/integration/live_control/test_live_smoke.py::LiveSmokeTests::test_a_real_running_session_accepts_a_steer_into_its_current_turn",
    "class": "real_provider",
    "receipt_assertion": "nonce_and_typed",
    "status": "pass",
    "scope": "one real steer",
    "tested_head": "0123456789abcdef0123456789abcdef01234567",
    "venue": "coordinator host",
    "receipt": "accepted_current_turn",
    "nonce_observed": True,
    "request_index": 2,
    "request_count": 3,
    "spend_usd": 0.12,
    "exit": "clean",
    "cleanup": "no stray process, no leftover socket",
}


def shipped() -> dict[str, object]:
    return load_matrix(MATRIX_PATH)


def problems_of(matrix: dict[str, object]) -> list[str]:
    return ProofMatrixCheck(matrix, REPO).problems()


def row_named(matrix: dict[str, object], row_id: str) -> dict[str, object]:
    (found,) = [row for row in rows_of(matrix) if row["id"] == row_id]
    return found


def without_row(row_id: str) -> Callable[[dict[str, object]], None]:
    def mutate(matrix: dict[str, object]) -> None:
        matrix["row"] = [row for row in rows_of(matrix) if row["id"] != row_id]

    return mutate


def setting(row_id: str, **changes: object) -> Callable[[dict[str, object]], None]:
    def mutate(matrix: dict[str, object]) -> None:
        row_named(matrix, row_id).update(changes)

    return mutate


def adding_row(row: dict[str, object]) -> Callable[[dict[str, object]], None]:
    def mutate(matrix: dict[str, object]) -> None:
        matrix["row"] = [*rows_of(matrix), copy.deepcopy(row)]

    return mutate


def adding_real_row(**changes: object) -> Callable[[dict[str, object]], None]:
    return adding_row({**_REAL_ROW, **changes})


def dropping_from_real_row(field: str) -> Callable[[dict[str, object]], None]:
    return adding_row({key: value for key, value in _REAL_ROW.items() if key != field})


def without_required_cell(cell: str) -> Callable[[dict[str, object]], None]:
    def mutate(matrix: dict[str, object]) -> None:
        matrix["required"] = {"cells": sorted(required_cells_of(matrix) - {cell})}
        stripped = [{**row, "cells": [name for name in cells_of(row) if name != cell]} for row in rows_of(matrix)]
        matrix["row"] = [row for row in stripped if row["cells"]]

    return mutate


def dropping_a_scope(matrix: dict[str, object]) -> None:
    del row_named(matrix, "duplicate_key_inbox")["scope"]


def repeating_a_row(matrix: dict[str, object]) -> None:
    adding_row(row_named(matrix, "duplicate_key_inbox"))(matrix)


def dropping_control(category: str) -> Callable[[dict[str, object]], None]:
    def mutate(matrix: dict[str, object]) -> None:
        matrix["negative_control"] = [control for control in controls_of(matrix) if control["category"] != category]

    return mutate


def setting_control(control_id: str, **changes: object) -> Callable[[dict[str, object]], None]:
    def mutate(matrix: dict[str, object]) -> None:
        (control,) = [control for control in controls_of(matrix) if control["id"] == control_id]
        control.update(changes)

    return mutate


def test_the_shipped_matrix_has_no_problem() -> None:
    assert problems_of(shipped()) == []


def test_a_complete_real_provider_row_is_accepted() -> None:
    matrix = copy.deepcopy(shipped())
    existing = set(problems_of(matrix))
    adding_real_row()(matrix)

    assert set(problems_of(matrix)) == existing


BAD_MATRICES = {
    "a required cell loses its only row": (
        without_row("duplicate_key_inbox"),
        "required cell controller/send/any/accepted_inbox_read has no row",
    ),
    "a node names a function no file defines": (
        setting(
            "duplicate_key_inbox",
            node="tests/integration/live_control/test_live_duplicate.py::test_gone",
        ),
        "which no file defines",
    ),
    "a node names a file that is not there": (
        setting("duplicate_key_inbox", node="tests/teatree_box_probe/test_nothing.py::test_x"),
        "which no file defines",
    ),
    "a node that names a helper function, not a test": (
        setting(
            "duplicate_key_inbox",
            node="tests/teatree_box_probe/test_recipient_disconnect.py::_send_while_the_recipient_disconnects",
        ),
        "which no file defines",
    ),
    "a pass row that only needs an inbox OR": (
        setting("duplicate_key_inbox", receipt_assertion="or_inbox"),
        "not nonce_and_typed",
    ),
    "a pass row that exited with a failure": (
        setting("duplicate_key_inbox", exit="failed"),
        "its exit is 'failed', not clean",
    ),
    "a pass row that was never run": (setting("duplicate_key_inbox", **{"class": "not_run"}), "pass but class not_run"),
    "a not-run row without a reason": (setting("pairing_claude_to_claude", reason=" "), "without a reason"),
    "a Pydantic live row that stopped reading as pending": (
        setting("pydantic_live_sender", reason="skipped"),
        PYDANTIC_PENDING,
    ),
    "a row on a cell the matrix does not require": (
        setting("duplicate_key_inbox", cells=["controller/nothing/any/offline"]),
        "not a required cell",
    ),
    "a row without its claim": (dropping_a_scope, "lacks scope"),
    "a class outside the vocabulary": (setting("duplicate_key_inbox", **{"class": "wishful"}), "has class 'wishful'"),
    "the restart label lost": (
        setting("restart_temporary_broker", label="restart"),
        "must keep the label 'temporary-broker restart'",
    ),
    "the ancestry label lost": (
        setting("permission_denial_patched_ancestry", label=""),
        "must keep the label 'patched ancestry'",
    ),
    "a named gap promoted to partial": (
        setting("gap_container_recreation", status="partial", reason="x"),
        "gap row gap_container_recreation",
    ),
    "a named gap deleted": (without_row("gap_real_process_ancestry"), "gap row gap_real_process_ancestry"),
    "a real run without its spend": (dropping_from_real_row("spend_usd"), "real_provider without spend_usd"),
    "a real run without its head": (dropping_from_real_row("tested_head"), "real_provider without tested_head"),
    "a real run with an abbreviated head": (
        adding_real_row(tested_head="0123456"),
        "tested_head is not a full lowercase 40-hex commit",
    ),
    "a real run whose spend is a flag": (adding_real_row(spend_usd=True), "neither a number nor 'unknown'"),
    "a real pass run that never saw its nonce": (adding_real_row(nonce_observed=False), "nonce_observed is not true"),
    "a real run with an unknown exit": (adding_real_row(exit="shrugged"), "exit is not one of"),
    "a duplicate row id": (repeating_a_row, "used twice"),
    "a missing negative control": (dropping_control("cleanup"), "no negative control for cleanup"),
    "a negative control on a seam no source defines": (
        setting_control("routing", seam="teatree.loop.slack_answer.session_routing._nothing"),
        "which no source defines",
    ),
    "a negative control on a target no file defines": (
        setting_control("admission", targets=["tests/teatree_box_probe/test_nothing.py::test_x"]),
        "which no file defines",
    ),
    "a negative control that disables nothing known": (setting_control("binding", disable="shrug"), "unknown disable"),
    "a credential in a scope": (
        setting("duplicate_key_inbox", scope="token ghp_abcdefghijklmnopqrstuvwxyz0123456789"),
        "a credential shape",
    ),
    "a credential after an escaped newline": (
        setting("duplicate_key_inbox", scope="seen\\nsk-abcdefghijklmnopqrstuvwxyz0123"),
        "a credential shape",
    ),
    "a credential after an escaped tab": (
        setting("duplicate_key_inbox", scope="seen\\tglpat-abcdefghijklmnop"),
        "a credential shape",
    ),
    "a private path": (setting("duplicate_key_inbox", scope="read from /home/someone/.config/x"), "a private path"),
    "a long hex string that is not a head": (
        setting("duplicate_key_inbox", scope="digest " + "ab" * 32),
        "a long hex run",
    ),
    "a long base64 string": (
        setting("duplicate_key_inbox", scope="blob Qk9HVVNfQkFTRTY0X1NUUklOR19XSVRIX0RJR0lUUzEyMzQ1Njc4OTBhYmM"),
        "a long base64 run",
    ),
}


@pytest.mark.parametrize(("mutate", "expected"), BAD_MATRICES.values(), ids=list(BAD_MATRICES))
def test_the_validator_refuses_a_bad_matrix(mutate: Callable[[dict[str, object]], None], expected: str) -> None:
    matrix = copy.deepcopy(shipped())
    existing = set(problems_of(matrix))
    mutate(matrix)

    assert any(expected in problem for problem in set(problems_of(matrix)) - existing)


def literal_matrix(
    *, provenance: str = "ran in CI", required_note: str = "pinned", cell: str = "controller/x"
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "provenance": provenance,
        "required": {"note": required_note, "cells": [cell]},
        "row": [],
        "negative_control": [],
    }


LEAKS_OUTSIDE_ROWS_AND_CONTROLS = {
    "top-level metadata": (
        literal_matrix(provenance="captured under /home/someone/run"),
        "provenance holds a private path",
    ),
    "a key of the required table": (
        literal_matrix(required_note="token ghp_abcdefghijklmnopqrstuvwxyz0123456789"),
        "required.note holds a credential shape",
    ),
    "a required cell": (literal_matrix(cell="/home/someone/cell"), "required.cells[0] holds a private path"),
}


@pytest.mark.parametrize(
    ("matrix", "expected"), LEAKS_OUTSIDE_ROWS_AND_CONTROLS.values(), ids=list(LEAKS_OUTSIDE_ROWS_AND_CONTROLS)
)
def test_a_leak_anywhere_in_the_matrix_is_named_by_its_location(matrix: dict[str, object], expected: str) -> None:
    assert [problem for problem in problems_of(matrix) if " holds " in problem] == [expected]


def test_a_required_cell_cannot_be_dropped_together_with_the_rows_that_cover_it() -> None:
    unflagged: list[str] = []
    for cell in sorted(required_cells_of(shipped())):
        matrix = copy.deepcopy(shipped())
        without_required_cell(cell)(matrix)
        if f"pinned required cell {cell} is missing from [required]" not in problems_of(matrix):
            unflagged.append(cell)

    assert unflagged == []


@pytest.mark.parametrize("field", REAL_PROVIDER_FIELDS)
def test_a_real_provider_row_needs_every_receipt_field(field: str) -> None:
    matrix = copy.deepcopy(shipped())
    existing = set(problems_of(matrix))
    dropping_from_real_row(field)(matrix)

    assert any(f"real_provider without {field}" in problem for problem in set(problems_of(matrix)) - existing)


def test_a_baseline_row_cannot_be_removed() -> None:
    assert missing_baseline_ids(shipped(), BASELINE_IDS) == []

    matrix = copy.deepcopy(shipped())
    without_row("pairing_claude_to_claude")(matrix)

    assert missing_baseline_ids(matrix, BASELINE_IDS) == ["pairing_claude_to_claude"]


def test_the_interactive_row_that_accepts_an_inbox_or_is_not_a_pass() -> None:
    row = row_named(shipped(), "attended_claude_interactive")

    assert (row["receipt_assertion"], row["status"]) == ("or_inbox", "not_run")


def test_a_full_commit_is_a_tested_head_and_nothing_else() -> None:
    head = "0123456789abcdef0123456789abcdef01234567"

    assert secret_shape(head, "tested_head") is None
    assert secret_shape(head, "scope") == "a long hex run"


def test_a_long_test_name_is_not_a_secret() -> None:
    node = "tests/teatree_box_probe/test_worker_restart.py::test_a_worker_killed_with_a_steer_in_flight_leaves_unknown_delivery_and_nothing_replays"

    assert secret_shape(node, "node") is None


def test_a_name_a_module_only_imports_is_not_a_seam_it_defines(tmp_path: Path) -> None:
    package = tmp_path / "src" / "pkg"
    package.mkdir(parents=True)
    (package / "home.py").write_text("def seam() -> None: ...\nLIMIT = 3\n", encoding="utf-8")
    (package / "reexport.py").write_text("from pkg.home import LIMIT, seam\n", encoding="utf-8")
    check = ProofMatrixCheck({}, tmp_path)

    assert (check.seam_defined("pkg.home.seam"), check.seam_defined("pkg.home.LIMIT")) == (True, True)
    assert (check.seam_defined("pkg.reexport.seam"), check.seam_defined("pkg.reexport.LIMIT")) == (False, False)
