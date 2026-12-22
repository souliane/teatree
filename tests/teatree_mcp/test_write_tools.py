"""Tests for the teatree-own MCP write tools.

Each tool is exercised end to end through ``MCPServer.call_tool`` against the
test DB, proving the handler reaches the same seam the ``t3`` CLI calls and
that the seam's gates fire identically over MCP.
"""

import asyncio
import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase

from teatree.cli.review.evidence_gate import FindingEvidence
from teatree.core.modelkit.owner_decision import OWNER_ANSWER_ROUTE
from teatree.core.models import (
    ConfigSetting,
    DeferredQuestion,
    E2eMandatoryRun,
    MergeClear,
    Session,
    Task,
    Ticket,
    Worktree,
)
from teatree.core.notify_types import NotifyOutcome
from teatree.core.worktree.occupancy import WorktreeOccupiedError, acquire, occupancy_holder, task_holder_id
from teatree.mcp import review_seam, review_write_tools, write_tools
from teatree.mcp.review_seam import SeamNote, register_review_post_seam
from teatree.mcp.server import build_server
from tests._evidence_note_forge import EvidenceNote, NoteForge, note_forge
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests._owner_channel import OWNER_DECISION
from tests.factories import MergeClearFactory, TaskFactory, TicketFactory
from tests.teatree_core.conftest import record_test_run_for_test
from tests.teatree_core.pr_command._shared import _MOCK_OVERLAY
from tests.teatree_mcp._call_tool_result import payloads as _payloads
from tests.teatree_mcp._call_tool_result import structured as _structured

_NOW = datetime.now(tz=UTC)
_DELIVERED = NotifyOutcome(sent=True, channel="D-USER", ts="1700000000.000000", permalink="https://x/p1")


def _call(tool: str, args: dict[str, Any]) -> Any:
    return _payloads(async_to_sync(build_server().call_tool)(tool, args))[0]


def _review_post_descriptions() -> dict[str, str]:
    tools = asyncio.run(build_server().list_tools())
    return {tool.name: tool.description or "" for tool in tools if tool.name.startswith("review_post_")}


class TestNotifyTicketRouting(TestCase):
    def test_mcp_dm_passes_invoking_ticket_to_notification(self) -> None:
        ticket = Ticket.objects.create(short_description="Bound")
        with (
            patch("teatree.agents.invoking_ticket.resolve_invoking_ticket", return_value=ticket),
            patch("teatree.mcp.write_tools.notify_user_outcome", return_value=_DELIVERED) as notify,
        ):
            result = async_to_sync(write_tools._notify_user)("ticket note", idempotency_key="mcp-ticket-note")

        assert result["sent"]
        assert notify.call_args.kwargs["options"].ticket_id == ticket.pk
        assert (result["channel"], result["ts"], result["permalink"]) == ("D-USER", "1700000000.000000", "https://x/p1")

    def test_mcp_dm_without_a_slack_ts_is_not_reported_sent(self) -> None:
        with patch("teatree.mcp.write_tools.notify_user_outcome", return_value=NotifyOutcome(sent=True)):
            result = async_to_sync(write_tools._notify_user)("ticket note", idempotency_key="mcp-no-ts")

        assert result["ok"] is False
        assert result["sent"] is False
        assert "no Slack message ts" in result["detail"]

    def test_mcp_reply_preserves_the_card_thread(self) -> None:
        with patch("teatree.mcp.write_tools.notify_user_outcome", return_value=_DELIVERED) as notify:
            result = async_to_sync(write_tools._notify_user)(
                "The rule says to decide settled questions.",
                idempotency_key="card-discussion:335.2:reply",
                thread_ts="335.1",
            )

        assert result["sent"]
        assert notify.call_args.kwargs["options"].thread_ts == "335.1"


class TestConfigSettingSetGateRefusal(TestCase):
    def test_plain_setting_is_written_with_registry_validation(self) -> None:
        result = _call("config_setting_set", {"key": "provision_max_concurrency", "value": "4"})

        assert result["ok"] is True
        assert ConfigSetting.objects.get_effective("provision_max_concurrency", scope="") == 4

    def test_gate_keys_are_refused_and_never_written(self) -> None:
        for key in (
            "foreign_branch_push_gate_enabled",  # cold-hook gate wire
            "renovate_author_logins",  # safety posture: the write is an authorization
            "overlays",  # registry row
            "operator_oauth_apps",  # a secret (cold-read)
        ):
            with pytest.raises(Exception, match="refused"):
                _call("config_setting_set", {"key": key, "value": "false"})
            assert not ConfigSetting.objects.filter(key=key).exists()

    def test_refuse_reason_empty_for_plain_keys(self) -> None:
        assert write_tools.refuse_reason("provision_max_concurrency") == ""
        assert write_tools.refuse_reason("review_skill_alternates") == ""


class TestCliErrorPrimitiveSurfacesStructured(TestCase):
    # The wrapped commands signal input errors with SystemExit/typer.Exit — a
    # BaseException MCPServer does NOT wrap, so without the guard the tool call
    # crashes. Each error path must instead surface as a caught error carrying the
    # command's own message. (pytest.raises(Exception) would NOT catch a bare
    # SystemExit, so these are RED on the unguarded code.)
    def test_config_setting_unknown_key_surfaces_message(self) -> None:
        with pytest.raises(Exception, match="not a known config setting"):
            _call("config_setting_set", {"key": "totally_unknown_setting_xyz", "value": "1"})

    def test_config_setting_invalid_json_surfaces_message(self) -> None:
        with pytest.raises(Exception, match="invalid JSON"):
            _call("config_setting_set", {"key": "provision_max_concurrency", "value": "not-json{"})

    def test_config_setting_inconsistent_harness_provider_pair_is_refused(self) -> None:
        # The same write-time cross-key guard fires through the MCP seam
        # (which wraps the CLI), surfacing the refusal as a structured error with
        # the store left untouched — not a silent accept that dooms every dispatch.
        with pytest.raises(Exception, match="refused config write"):
            _call("config_setting_set", {"key": "agent_harness_provider", "value": '"openai_compatible"'})
        assert not ConfigSetting.objects.filter(key="agent_harness_provider").exists()

    def test_question_answer_unknown_id_surfaces_message(self) -> None:
        with pytest.raises(Exception, match="not found or already resolved"):
            _call("question_answer", {"question_id": 999999, "text": "yes"})


class TestTaskBookkeeping(TestCase):
    def test_task_complete_marks_completed(self) -> None:
        task = TaskFactory(status=Task.Status.PENDING)

        result = _call("task_complete", {"task_id": task.pk})

        task.refresh_from_db()
        assert result["ok"] is True
        assert task.status == Task.Status.COMPLETED

    def test_task_fail_marks_failed(self) -> None:
        task = TaskFactory(status=Task.Status.PENDING)

        _call("task_fail", {"task_id": task.pk})

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_task_fail_keeps_a_live_holders_checkout_claim(self) -> None:
        """Any MCP client may fail any task mid-run, so the fail is third-party."""
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        task.claim(claimed_by="worker-1", claimed_by_session="sess-1")
        checkout = tempfile.mkdtemp()
        self.addCleanup(lambda: Path(checkout).exists() and Path(checkout).rmdir())
        worktree = Worktree.objects.create(
            ticket=ticket,
            repo_path="souliane/teatree",
            branch="feat/4872",
            state=Worktree.State.PROVISIONED,
            extra={"worktree_path": checkout},
        )
        acquire(worktree, holder=task_holder_id(task), holder_session=task.claimed_by_session)

        _call("task_fail", {"task_id": task.pk, "reason": "test: failed over MCP"})

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        held = occupancy_holder(Worktree.objects.get(pk=worktree.pk))
        assert held is not None
        assert held.holder == task_holder_id(task)
        with pytest.raises(WorktreeOccupiedError):
            acquire(Worktree.objects.get(pk=worktree.pk), holder="task:999999", holder_session="")


class TestQuestionAnswer(TestCase):
    def test_answers_a_pending_question(self) -> None:
        row = DeferredQuestion.record("Proceed with the rollout?")

        result = _call("question_answer", {"question_id": row.pk, "text": "yes"})

        row.refresh_from_db()
        assert result["ok"] is True
        assert row.answered_at is not None

    def test_mcp_question_answer_on_owner_row_is_refused(self) -> None:
        row = DeferredQuestion.record("Proceed with the rollout?", **OWNER_DECISION)

        result = _call("question_answer", {"question_id": row.pk, "text": "yes"})

        row.refresh_from_db()
        assert result["ok"] is False
        assert OWNER_ANSWER_ROUTE in result["refused"]
        assert row.is_pending


class TestLifecycleTools(TestCase):
    def test_record_e2e_run_keeps_its_published_input_and_output_schemas(self) -> None:
        fixture = Path(__file__).parents[1] / "fixtures/mcp/record_e2e_run_schema.json"
        expected = json.loads(fixture.read_text())
        tool = next(tool for tool in asyncio.run(build_server().list_tools()) if tool.name == "record_e2e_run")

        assert {"input_schema": tool.input_schema, "output_schema": tool.output_schema} == expected

    def test_visit_phase_records_on_the_session(self) -> None:
        ticket = TicketFactory(state=Ticket.State.WORK_STARTED)
        record_test_run_for_test(ticket, Path(self.enterContext(tempfile.TemporaryDirectory())))

        _call("ticket_visit_phase", {"ticket": str(ticket.pk), "phase": "testing"})

        visited, _details = ticket.aggregate_phase_records()
        assert "testing" in visited

    def test_record_e2e_run_writes_the_attestation(self) -> None:
        ticket = TicketFactory(state=Ticket.State.WORK_STARTED, issue_url="https://gitlab.com/acme/widgets/-/issues/1")
        posted = NoteForge(issue_notes=[EvidenceNote(1, head_sha="a" * 40, marker=ticket.issue_url).raw()])

        with note_forge(posted):
            response = async_to_sync(build_server().call_tool)(
                "record_e2e_run",
                {
                    "ticket": str(ticket.pk),
                    "spec": "e2e/smoke.spec.ts",
                    "result": "green",
                    "head_sha": "a" * 40,
                    "posted_url": f"{ticket.issue_url}#note_1",
                    "target": "qa",
                },
            )

        assert _payloads(response)[0] == _structured(response)
        assert E2eMandatoryRun.has_green_evidence(ticket, "a" * 40) is True
        assert E2eMandatoryRun.objects.get(ticket=ticket, head_sha="a" * 40).target == "qa"
        assert posted.read == [ticket.issue_url]

    def test_record_e2e_run_records_the_tenant_and_target_its_posted_note_states(self) -> None:
        ticket = TicketFactory(state=Ticket.State.WORK_STARTED, issue_url="https://gitlab.com/acme/widgets/-/issues/1")
        note = EvidenceNote(1, head_sha="a" * 40, marker=ticket.issue_url, stated="Tenant: tenanta\nTarget: dev").raw()

        with note_forge(NoteForge(issue_notes=[note])):
            _call(
                "record_e2e_run",
                {
                    "ticket": str(ticket.pk),
                    "spec": "e2e/smoke.spec.ts",
                    "head_sha": "a" * 40,
                    "posted_url": f"{ticket.issue_url}#note_1",
                },
            )

        run = E2eMandatoryRun.objects.get(ticket=ticket)
        assert (run.tenant, run.target) == ("tenanta", "dev")


class TestShipAndMergeGatePreservation(TestCase):
    @pytest.mark.usefixtures("readable_ship_tree")
    def test_pr_create_blocks_without_visited_phases(self) -> None:
        # The shipping gate must fire identically over MCP: a worktree'd ticket
        # with no testing/reviewing phases visited ⇒ structured gate failure,
        # no state change.
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)
        Session.objects.create(ticket=ticket, overlay="test")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="/tmp/backend",
            branch="feature-branch",
            extra={"worktree_path": "/tmp/backend"},
        )

        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            result = _call("pr_create", {"ticket": str(ticket.pk)})

        ticket.refresh_from_db()
        assert result["allowed"] is False
        assert "missing" in result
        assert ticket.state == Ticket.State.WORK_STARTED

    def test_pr_merge_unknown_clear_is_refused(self) -> None:
        result = _call("pr_merge", {"clear_id": 999999})

        assert result["merged"] is False
        assert "not found" in result["error"]

    def test_pr_merge_substrate_clear_without_human_authorization_escalates(self) -> None:
        # §17.8: a substrate-class CLEAR is never auto-merged — the hold must
        # fire identically over MCP.
        clear = MergeClearFactory(substrate=True, host_kind="gitlab", ticket__state=Ticket.State.REVIEW_REQUESTED)

        with patch_gitlab(GitLabApiStub(sha=clear.reviewed_sha)):
            result = _call("pr_merge", {"clear_id": clear.pk})

        assert result["merged"] is False
        assert result["escalated"]
        assert clear.ticket.pk == MergeClear.objects.get(pk=clear.pk).ticket.pk

    def test_the_consent_and_approval_records_stay_on_the_cli(self) -> None:
        names = {tool.name for tool in asyncio.run(build_server().list_tools())}

        assert {n for n in names if "approve" in n} == {"review_approve"}
        assert {n for n in names if "e2e" in n} == {"record_e2e_run"}
        assert not {n for n in names if "bypass" in n}


class _SeamRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post_comment(self, repo: str, mr: int, note: SeamNote, *, live: bool = False) -> tuple[str, int]:
        self.calls.append(("comment", {"repo": repo, "mr": mr, "note": note, "live": live}))
        return ("posted", 0)

    def approve(self, repo: str, mr: int, *, forge: str = "") -> tuple[str, int]:
        self.calls.append(("approve", {"repo": repo, "mr": mr, "forge": forge}))
        return ("OK approved !7", 0)

    def author(self, repo: str, mr: int) -> str:
        return "factory-bot"


class TestReviewPostTools(TestCase):
    def test_default_comment_routes_as_draft_through_the_registered_seam(self) -> None:
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            result = _call(
                "review_post_comment",
                {"repo": "acme/widgets", "mr": 7, "finding": {"note": "nit: rename"}},
            )

        assert result == {"message": "posted", "code": 0}
        assert recorder.calls[0][0] == "comment"
        assert recorder.calls[0][1]["live"] is False

    def test_post_comment_threads_the_live_flag_to_the_gated_seam(self) -> None:
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            _call(
                "review_post_comment",
                {"repo": "acme/widgets", "mr": 7, "finding": {"note": "blocker: bug"}, "live": True},
            )

        assert recorder.calls[0][1]["live"] is True

    def test_the_seam_is_built_for_the_repo_the_tool_names(self) -> None:
        """The target repo reaches the seam FACTORY, not just the post call.

        The service resolves its base URL and token from the repo it was built
        for, so a factory that never sees the repo falls back to ambient overlay
        resolution — the multi-overlay outage.
        """
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder) as seam:
            _call("review_post_comment", {"repo": "acme/widgets", "mr": 7, "finding": {"note": "nit: rename"}})

        assert seam.call_args.args == ("acme/widgets",)


class TestReviewSeamRegistration(TestCase):
    def test_cli_import_registers_the_review_service_seam(self) -> None:
        import teatree.cli  # noqa: F401 — the import side-effect under test registers the seam

        # The factory resolves the token for the named repo; stub the resolution so the
        # registration proof does not depend on how the environment is credentialed.
        with patch("teatree.cli.review.service.ReviewService.get_gitlab_token", return_value="tok"):
            seam = review_seam.review_post_seam("acme/widgets")
        assert callable(seam.post_comment)

    def test_unregistered_seam_fails_loud(self) -> None:
        original = review_seam._factory
        review_seam.register_review_post_seam(review_seam._unregistered_factory)
        try:
            with pytest.raises(RuntimeError, match="not registered"):
                review_seam.review_post_seam("acme/widgets")
        finally:
            register_review_post_seam(original)


class TestReviewToolsCarryInlineAnchors(TestCase):
    """Inline anchoring is MCP-native — the review doctrine posts one finding per ``path:line``.

    The tools carried no anchor, so every correctly-shaped finding was forced onto the
    containerized CLI (two ~32s process startups per comment on this host). The seam is
    the same gated ``ReviewService``; only the transport changes.
    """

    def test_post_comment_threads_the_inline_anchor(self) -> None:
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            _call(
                "review_post_comment",
                {
                    "repo": "acme/widgets",
                    "mr": 7,
                    "finding": {"note": "blocker: bug", "anchor": "src/a.py:42"},
                    "live": True,
                },
            )

        assert recorder.calls[0][1] == {
            "repo": "acme/widgets",
            "mr": 7,
            "note": SeamNote(note="blocker: bug", anchor=("src/a.py", 42)),
            "live": True,
        }

    def test_default_comment_threads_the_inline_anchor(self) -> None:
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            _call(
                "review_post_comment",
                {"repo": "acme/widgets", "mr": 7, "finding": {"note": "nit", "anchor": "b.py:3"}},
            )

        assert recorder.calls[0][1]["note"].anchor == ("b.py", 3)

    def test_a_blank_anchor_posts_a_general_note(self) -> None:
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            _call("review_post_comment", {"repo": "acme/widgets", "mr": 7, "finding": {"note": "verdict"}})

        assert recorder.calls[0][1]["note"].anchor is None

    def test_a_malformed_anchor_is_refused_before_the_seam(self) -> None:
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            # "\u00b2" and "\u0664" both pass ``str.isdigit`` and split ``int()`` two
            # ways: the first RAISES out of the handler, the second parses quietly as 4.
            for anchor in ("b.py", "b.py:", ":3", "b.py:zero", "b.py:0", "b.py:\u00b2", "b.py:\u0664"):
                result = _call(
                    "review_post_comment",
                    {"repo": "acme/widgets", "mr": 7, "finding": {"note": "nit", "anchor": anchor}},
                )
                assert result["code"] == 2, anchor
                assert "path/to/file.py:LINE" in result["message"]

        assert recorder.calls == []

    def test_the_descriptions_advertise_the_inline_anchor(self) -> None:
        descriptions = _review_post_descriptions()

        assert len(descriptions) == 2
        assert all("anchor" in description for description in descriptions.values())

    def test_the_descriptions_advertise_the_evidence_record(self) -> None:
        # A tool whose schema takes evidence but whose blurb never says so leaves the
        # agent posting "X is broken" bodies the gate refuses, back on the CLI.
        assert all("evidence" in description for description in _review_post_descriptions().values())


class TestReviewToolsCarryTheEvidenceRecord(TestCase):
    """The commonest finding shape a review has is the one the gate refuses bare.

    "X is wrong / broken / missing" needs the receipts, and with no ``evidence``
    on these tools that finding had to go back to the ``t3`` CLI they exist to replace —
    fail-closed, so safe, but it left the batch agents are now told to prefer unable to
    post most of what a review actually says.
    """

    _EVIDENCE = '{"master_check_paths": ["src/a.py:42"], "confidence": "verified"}'

    def test_post_comment_threads_the_evidence_and_the_escapes(self) -> None:
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            _call(
                "review_post_comment",
                {
                    "repo": "acme/widgets",
                    "mr": 7,
                    "finding": {
                        "note": "HIGH (correctness): the retry is missing from the new path.",
                        "anchor": "src/a.py:42",
                        "evidence": self._EVIDENCE,
                        "allow_bloat": True,
                    },
                },
            )

        posted = recorder.calls[0][1]["note"]
        assert posted.evidence_json == self._EVIDENCE
        assert posted.allow_bloat is True
        assert posted.force_general is False

    def test_default_comment_threads_the_evidence(self) -> None:
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            _call(
                "review_post_comment",
                {
                    "repo": "acme/widgets",
                    "mr": 7,
                    "finding": {"note": "the helper is missing", "evidence": self._EVIDENCE},
                },
            )

        assert recorder.calls[0][1]["note"].evidence_json == self._EVIDENCE

    def test_the_batch_carries_evidence_per_comment_not_per_batch(self) -> None:
        recorder = _BatchSeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            _call(
                "review_post_comments",
                {
                    "repo": "acme/widgets",
                    "mr": 7,
                    "comments": [
                        {"note": "the retry is missing", "anchor": "src/a.py:42", "evidence": self._EVIDENCE},
                        {"note": "Nit: rename this helper.", "anchor": "src/b.py:3", "force_general": True},
                    ],
                },
            )

        notes = recorder.calls[0][1]["notes"]
        assert [item.evidence_json for item in notes] == [self._EVIDENCE, ""]
        assert [item.force_general for item in notes] == [False, True]


class _BatchSeamRecorder(_SeamRecorder):
    """A seam that also serves the batch surface."""

    def post_comments(self, repo: str, mr: int, notes: list[SeamNote], *, live: bool = False) -> tuple[str, int]:
        self.calls.append(("batch", {"repo": repo, "mr": mr, "notes": list(notes), "live": live}))
        return ("posted 2", 0)


class TestReviewCommentsPostAsOneBatch(TestCase):
    """One review is N findings, and the authorization ceremony is per-REVIEW, not per-finding.

    Each live comment previously needed its own recorded authorization and its own pair of
    ~32s CLI process starts, so a six-finding review paid the whole dance six times.
    """

    def test_the_batch_threads_every_anchored_note_through_the_seam(self) -> None:
        recorder = _BatchSeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            result = _call(
                "review_post_comments",
                {
                    "repo": "acme/widgets",
                    "mr": 7,
                    "comments": [
                        {"note": "blocker: the retry is gone", "anchor": "src/a.py:42"},
                        {"note": "verdict: two blockers"},
                    ],
                    "live": True,
                },
            )

        assert result["code"] == 0
        assert recorder.calls[0][1]["notes"] == [
            SeamNote(note="blocker: the retry is gone", anchor=("src/a.py", 42)),
            SeamNote(note="verdict: two blockers"),
        ]
        assert recorder.calls[0][1]["live"] is True

    def test_a_malformed_anchor_refuses_the_whole_batch_before_the_seam(self) -> None:
        recorder = _BatchSeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            result = _call(
                "review_post_comments",
                {
                    "repo": "acme/widgets",
                    "mr": 7,
                    "comments": [{"note": "ok", "anchor": "src/a.py:42"}, {"note": "nit", "anchor": "src/b.py:zero"}],
                },
            )

        assert result["code"] == 2
        assert "comment 2" in result["message"]
        assert recorder.calls == []

    def test_a_comment_with_no_note_is_refused(self) -> None:
        recorder = _BatchSeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            result = _call("review_post_comments", {"repo": "acme/widgets", "mr": 7, "comments": [{"anchor": "a:1"}]})

        assert result["code"] == 2
        assert "no 'note'" in result["message"]
        assert recorder.calls == []

    def test_the_descriptions_advertise_the_batch(self) -> None:
        assert "Prefer this over" in _review_post_descriptions()["review_post_comments"]


class TestEvidenceMayBeTheMappingAModelNaturallyPasses(TestCase):
    """`finding` is a mapping, so `evidence` inside it arrives as one too.

    The tool descriptions call evidence "the record as JSON", and the surrounding
    keys are real values -- so a mapping is the shape a model passes. `str()` on it
    yields a Python repr with single quotes, which `FindingEvidence.from_json` rejects,
    so the finding class the batch exists to post could not be posted naturally.
    Accepting a mapping must not degrade into accepting anything: a value that is
    neither is refused naming its type, not stringified.
    """

    _MAPPING: ClassVar[dict[str, Any]] = {
        "master_check_paths": ["src/teatree/cli/review/service.py:42"],
        "confidence": "verified",
    }
    _STRING = '{"master_check_paths": ["src/teatree/cli/review/service.py:42"], "confidence": "verified"}'

    def test_a_mapping_round_trips_through_the_single_evidence_parser(self) -> None:
        built = review_write_tools._seam_note({"note": "the retry is missing", "evidence": self._MAPPING})

        assert isinstance(built, SeamNote)
        assert FindingEvidence.from_json(built.evidence_json) == FindingEvidence(
            master_check_paths=["src/teatree/cli/review/service.py:42"], confidence="verified"
        )

    def test_a_string_passes_through_byte_identical(self) -> None:
        built = review_write_tools._seam_note({"note": "the retry is missing", "evidence": self._STRING})

        assert isinstance(built, SeamNote)
        assert built.evidence_json == self._STRING

    def test_an_absent_or_empty_evidence_stays_empty(self) -> None:
        for finding in ({"note": "nit"}, {"note": "nit", "evidence": ""}, {"note": "nit", "evidence": None}):
            built = review_write_tools._seam_note(finding)
            assert isinstance(built, SeamNote), finding
            assert built.evidence_json == "", finding

    def test_a_value_that_is_neither_a_mapping_nor_a_string_is_refused_naming_its_type(self) -> None:
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            for evidence, type_name in ((42, "int"), (["src/a.py:42"], "list"), (True, "bool")):
                result = _call(
                    "review_post_comment",
                    {"repo": "acme/widgets", "mr": 7, "finding": {"note": "nit", "evidence": evidence}},
                )
                assert result["code"] == 2, evidence
                assert type_name in result["message"], (evidence, result["message"])
                assert "must be a JSON object" in result["message"], (evidence, result["message"])

        assert recorder.calls == []

    def test_a_mapping_json_cannot_serialise_is_refused_naming_the_reason_not_its_type(self) -> None:
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            result = _call(
                "review_post_comment",
                {
                    "repo": "acme/widgets",
                    "mr": 7,
                    "finding": {"note": "nit", "evidence": {"confidence": "verified", "checked_at": _NOW}},
                },
            )

        assert result["code"] == 2, result
        assert "serialis" in result["message"], result["message"]
        assert "datetime" in result["message"], result["message"]
        assert "must be a JSON object" not in result["message"], result["message"]
        assert recorder.calls == []

    def test_a_self_referential_mapping_is_refused_rather_than_crashing_the_tool(self) -> None:
        looping: dict[str, Any] = {"confidence": "verified"}
        looping["self"] = looping
        recorder = _SeamRecorder()
        with patch("teatree.mcp.review_write_tools.review_post_seam", return_value=recorder):
            result = _call(
                "review_post_comment",
                {"repo": "acme/widgets", "mr": 7, "finding": {"note": "nit", "evidence": looping}},
            )

        assert result["code"] == 2, result
        assert "serialis" in result["message"], result["message"]
        assert "Circular reference" in result["message"], result["message"]
        assert recorder.calls == []

    def test_a_mapping_carrying_a_bad_confidence_reaches_the_parser_that_refuses_it(self) -> None:
        built = review_write_tools._seam_note({"note": "nit", "evidence": {"confidence": "bogus"}})

        assert isinstance(built, SeamNote)
        with pytest.raises(ValueError, match="confidence"):
            FindingEvidence.from_json(built.evidence_json)

    def test_the_tool_descriptions_name_both_accepted_evidence_shapes(self) -> None:
        descriptions = _review_post_descriptions()

        assert len(descriptions) == 2
        assert all(
            "JSON object or its JSON string" in " ".join(description.split()) for description in descriptions.values()
        )


class TestTheMcpRecordAcceptsItsExplicitTenant(TestCase):
    def test_an_explicit_tenant_is_recorded_when_the_legacy_note_names_none(self) -> None:
        ticket = TicketFactory(state=Ticket.State.WORK_STARTED, issue_url="https://gitlab.com/acme/widgets/-/issues/1")
        posted = NoteForge(issue_notes=[EvidenceNote(1, head_sha="a" * 40, marker=ticket.issue_url).raw()])

        with note_forge(posted):
            result = _call(
                "record_e2e_run",
                {
                    "ticket": str(ticket.pk),
                    "spec": "e2e/smoke.spec.ts",
                    "head_sha": "a" * 40,
                    "posted_url": f"{ticket.issue_url}#note_1",
                    "target": "dev",
                    "tenant": "tenanta",
                },
            )

        assert result["recorded"] is True
        run = E2eMandatoryRun.objects.get(ticket=ticket)
        assert (run.tenant, run.target) == ("tenanta", "dev")
        assert posted.read == [ticket.issue_url]

    def test_an_explicit_tenant_cannot_contradict_its_verified_posted_note(self) -> None:
        ticket = TicketFactory(state=Ticket.State.WORK_STARTED, issue_url="https://gitlab.com/acme/widgets/-/issues/1")
        note = EvidenceNote(1, head_sha="a" * 40, marker=ticket.issue_url, stated="Tenant: tenantd\nTarget: dev").raw()

        with note_forge(NoteForge(issue_notes=[note])), pytest.raises(Exception, match="contradicts"):
            _call(
                "record_e2e_run",
                {
                    "ticket": str(ticket.pk),
                    "spec": "e2e/smoke.spec.ts",
                    "head_sha": "a" * 40,
                    "posted_url": f"{ticket.issue_url}#note_1",
                    "target": "dev",
                    "tenant": "tenanta",
                },
            )

        assert not E2eMandatoryRun.objects.filter(ticket=ticket).exists()
