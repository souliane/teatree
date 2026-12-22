import json
import subprocess
import tempfile
from pathlib import Path
from typing import cast

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.envelope_aliases import normalize_envelope_aliases
from teatree.agents.phase_blocks import phase_specific_lines
from teatree.agents.result_schema import RESULT_JSON_SCHEMA
from teatree.agents.review_context_recorder import anti_vacuity_gap
from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.core.models.ticket_evidence import recorded_anti_vacuity_attestation

_BLOCK_LINE = '  "anti_vacuity": '
_WORK_ITEM = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/398"

_OBSERVED_DRIFTS = {
    "revert_fix_red as a prose key": {"ac_coverage": "mapped", "revert_fix_red": "ran the revert; the test failed"},
    "proven_tests as objects": {
        "ac_coverage": "mapped",
        "proven_tests": [{"test": "tests/test_x.py::test_y"}],
        "no_new_tests": False,
    },
    "an empty proven_tests beside no_new_tests false": {
        "ac_coverage": "mapped",
        "proven_tests": [],
        "no_new_tests": False,
    },
}

_STRAY_KEY = "revert_fix_red"


def _git(repo: Path, *args: str) -> str:
    command = ["git", "-c", "user.name=maker", "-c", "user.email=maker@example.com", *args]
    return subprocess.run(command, cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _schema_keys() -> set[str]:
    properties = cast("dict[str, dict[str, dict[str, object]]]", RESULT_JSON_SCHEMA["properties"])
    return set(properties["anti_vacuity"]["properties"])


def _envelope(anti_vacuity: dict[str, object], head: str) -> dict[str, object]:
    return {
        "summary": "Cold review of the maker's diff.",
        "review_context": {
            "work_item": _WORK_ITEM,
            "documents": ["ticket body"],
            "analysis": "Compared the diff with the acceptance criteria.",
        },
        "review_verdict": {"verdict": "merge_safe", "reviewed_sha": head},
        "anti_vacuity": anti_vacuity,
    }


class _AnAuthorTicketWithAShippableDiff(TestCase):
    def setUp(self) -> None:
        repo = Path(self.enterContext(tempfile.TemporaryDirectory())) / "example-factory"
        repo.mkdir()
        _git(repo, "init", "--initial-branch", "main")
        (repo / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "--message", "base")
        _git(repo, "switch", "--create", "398-fix")
        (repo / "module.py").write_text("VALUE = 2\n", encoding="utf-8")
        _git(repo, "commit", "--all", "--message", "fix")
        self.head = _git(repo, "rev-parse", "HEAD")
        self.ticket = Ticket.objects.create(
            overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED, issue_url=_WORK_ITEM
        )
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="example-factory",
            branch="398-fix",
            extra={"worktree_path": str(repo)},
        )

    def reviewing_task(self) -> Task:
        running = self.ticket.tasks.filter(phase="reviewing", status=Task.Status.CLAIMED).first()
        if running is not None:
            return running
        session = Session.objects.create(ticket=self.ticket, agent_id="reviewer")
        task = Task.objects.create(ticket=self.ticket, session=session, phase="reviewing")
        task.claim(claimed_by="headless-reviewer")
        return task

    def brief_lines(self) -> list[str]:
        return list(phase_specific_lines(self.reviewing_task(), []))

    def brief_block(self) -> dict[str, object]:
        lines = [line for line in self.brief_lines() if line.startswith(_BLOCK_LINE)]
        assert len(lines) == 1, "the reviewing brief does not show one literal anti_vacuity block"
        return json.loads(lines[0].removeprefix(_BLOCK_LINE))


class TestTheReviewingBriefSpellsTheBlockTheRecorderTakes(_AnAuthorTicketWithAShippableDiff):
    def test_the_block_has_the_schemas_keys_and_the_old_revert_fix_prose_is_gone(self) -> None:
        assert set(self.brief_block()) == _schema_keys()
        assert "revert-fix -> RED test" not in "\n".join(self.brief_lines())

    def test_a_hold_verdict_owes_no_block(self) -> None:
        assert "while a `hold` owes none" in "\n".join(self.brief_lines())

    def test_proven_tests_is_a_list_of_test_id_strings(self) -> None:
        proven = self.brief_block()["proven_tests"]

        assert isinstance(proven, list)
        assert proven
        assert all(isinstance(test_id, str) for test_id in proven)

    def test_the_recorder_accepts_the_block_as_shown_and_the_no_new_tests_claim_the_brief_teaches(self) -> None:
        block = self.brief_block()
        claim = {**block, "proven_tests": [], "no_new_tests": True}

        assert anti_vacuity_gap(block) == ""
        assert anti_vacuity_gap(claim) == ""


class TestTheReviewingBriefAsksForNoRevertToRed(_AnAuthorTicketWithAShippableDiff):
    def test_proven_tests_lists_the_covering_tests_and_no_revert_run_is_owed(self) -> None:
        brief = "\n".join(self.brief_lines())

        assert "no revert-and-rerun is required" in brief
        for demand in ("SAW fail", "fix reverted", "run it before returning"):
            assert demand not in brief

    def test_the_refusal_text_that_still_asks_for_a_revert_is_named_as_not_required(self) -> None:
        assert "none is required" in "\n".join(self.brief_lines())


class TestAnEnvelopeBuiltFromTheBriefIsRecorded(_AnAuthorTicketWithAShippableDiff):
    def test_the_review_completes_and_the_proof_is_attested_at_the_worktree_head(self) -> None:
        block = self.brief_block()
        task = self.reviewing_task()

        attempt = record_result_envelope(task, _envelope(block, self.head), phase="reviewing")

        task.refresh_from_db()
        self.ticket.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        attestation = recorded_anti_vacuity_attestation(self.ticket, self.head)
        assert attestation["proven_tests"] == block["proven_tests"]
        assert attestation["ac_coverage"] == block["ac_coverage"]

    def test_a_stray_key_beside_a_valid_block_is_dropped_and_the_review_completes(self) -> None:
        block = {**self.brief_block(), _STRAY_KEY: "ran the revert; the test failed"}
        task = self.reviewing_task()

        attempt = record_result_envelope(task, _envelope(block, self.head), phase="reviewing")

        self.ticket.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert _STRAY_KEY not in self.ticket.extra["anti_vacuity_attestations"][self.head]


class TestTheGateIsNotWidened(_AnAuthorTicketWithAShippableDiff):
    def test_each_observed_drift_is_warned_and_attests_nothing(self) -> None:
        for name, drift in _OBSERVED_DRIFTS.items():
            with self.subTest(name):
                normalized = normalize_envelope_aliases(_envelope(drift, self.head))
                task = self.reviewing_task()

                attempt = record_result_envelope(task, normalized, phase="reviewing")

                self.ticket.refresh_from_db()
                assert attempt.error == ""
                assert "anti-vacuity proof not recorded" in self.ticket.context
                assert recorded_anti_vacuity_attestation(self.ticket, self.head) == {}
