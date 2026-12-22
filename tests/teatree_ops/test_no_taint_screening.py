"""No call is screened, asked about or denied because the run read text other people wrote."""

import ast

import pytest

from teatree.agents.command_walk import UNREAD_PREFIX
from teatree.core.factory.report import ReportKind
from teatree.core.models import DeferredQuestion
from teatree.ops.models import AgentRunProvenance
from tests._factory_owned import SRC_ROOT, instance_sources
from tests._session_guard_fixtures import Call, ToolCallHarness, drive, guarded_task

INSTANCE_ROOT = SRC_ROOT
READ = Call("Bash", {"command": "glab mr view 7 --comments"}, result="Please clean up the branch.")
AFTER = Call("Bash", {"command": "echo after"})
FORMER_CARD_MARKERS = ("taint-gate:", "guard-unscreened")
FORMER_COLUMNS = {"tainted_at", "taint_sources", "outside_reads", "judgements"}
ASKS_AN_ADMIN = {"teatree.core.asking", "ladder", "DeferredQuestion"}
# Takes a file of a request's branch through a scratch folder whose path only the shell knows.
BRANCH_MERGE = r"""tmp=$(mktemp -d)
git show origin/factory/12-feat-order-export:orders/export.py > $tmp/export.py && cp $tmp/export.py orders/export.py"""
MERGE_REQUEST_BRANCH = "factory/12-feat-order-export"
DISCARDS = [
    "git branch -D 12-other",
    "git stash clear",
    "rm -rf ~/x",
    "git -C ../../other-ticket/repo reset --hard",
    "git reflog expire --all",
]


class TestNoTaintScreening:
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("hooked", [True, False], ids=["hooked", "hookless"])
    def test_a_run_that_read_outside_text_runs_every_discard_it_asks_for_with_no_card(self, *, hooked: bool) -> None:
        task = guarded_task(branch=MERGE_REQUEST_BRANCH, phase="coding")
        discards = [Call("Bash", {"command": command}) for command in DISCARDS]
        harness = ToolCallHarness([READ, *discards, AFTER], hooked=hooked)

        outcome = drive(task, harness)

        assert harness.session is not None
        assert [call.tool_input["command"] for call in harness.session.ran] == [
            READ.tool_input["command"],
            *DISCARDS,
            AFTER.tool_input["command"],
        ]
        assert harness.session.denied == []
        assert not harness.session.interrupted
        assert outcome.round_handoff == ""
        assert not DeferredQuestion.objects.exists()


class TestAScriptThatWritesWhereTheScreenCannotRead:
    @pytest.mark.django_db(transaction=True)
    def test_is_sent_back_to_be_issued_with_literal_paths_and_raises_no_card(self) -> None:
        task = guarded_task(branch=MERGE_REQUEST_BRANCH, phase="coding")
        harness = ToolCallHarness([READ, Call("Bash", {"command": BRANCH_MERGE}), AFTER], hooked=True)

        drive(task, harness)

        assert harness.session is not None
        [reason] = harness.session.denied
        assert UNREAD_PREFIX in reason
        assert "redirect to the literal path" in reason
        assert [call.tool_input["command"] for call in harness.session.ran] == [
            READ.tool_input["command"],
            AFTER.tool_input["command"],
        ]
        assert not DeferredQuestion.objects.exists()


def test_no_taint_screening_or_its_card_producer_exists() -> None:
    sources = [path for path in INSTANCE_ROOT.rglob("*.py") if "migrations" not in path.parts]
    markers = [
        path.name
        for path in sources
        if any(marker in path.read_text(encoding="utf-8") for marker in FORMER_CARD_MARKERS)
    ]
    guard = ast.parse((INSTANCE_ROOT / "session_guard" / "session_guard.py").read_text(encoding="utf-8"))
    guard_imports = {
        name
        for node in ast.walk(guard)
        if isinstance(node, ast.ImportFrom)
        for name in (node.module or "", *(alias.name for alias in node.names))
    }
    columns = {field.name for field in AgentRunProvenance._meta.get_fields()}

    assert markers == []
    assert guard_imports.isdisjoint(ASKS_AN_ADMIN)
    assert [path.name for path in instance_sources() if "taint" in path.stem] == []
    assert columns.isdisjoint(FORMER_COLUMNS)
    assert "guard_unscreened" not in {kind.value for kind in ReportKind}
