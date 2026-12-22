"""Text other people wrote reaches an agent fenced, a cold review gets no ticket context, the run is guarded and an approval is second-opinioned.

Each patch looks its behaviour up on the overlay; with the lookup empty the core text stays as it was.
"""

import re
import sys
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.agents.answering_phase_block import answering_phase_lines
from teatree.agents.attempt_recorder import AttemptUsage
from teatree.agents.data_fence import unfenced
from teatree.agents.dispatch_preflight import review_diff_brief_lines, round_brief_lines
from teatree.agents.envelope_contract import refused_envelope_instruction
from teatree.agents.one_shot import OneShotSpec, _clean_room_options
from teatree.agents.phase_blocks import intake_survey_json
from teatree.agents.phase_handoff import _handoff_payload
from teatree.agents.prompt import (
    _format_pr_context,
    _parent_result_summary,
    _task_header_lines,
    _ticket_context_lines,
    build_system_context,
    build_task_prompt,
)
from teatree.agents.runner_outcomes import record_round_handoff
from teatree.agents.runner_stream import HarnessOutcome
from teatree.brief_fencing.untrusted_text import STANDING_LINE
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.landscape_artifact import LandscapeArtifact
from teatree.core.on_behalf_gate_recorded import OnBehalfPostBlockedError
from teatree.core.overlay_loader import get_all_overlays, get_overlay
from teatree.on_behalf_gate import OnBehalfVerdict
from teatree.ops.models import AgentRunProvenance
from teatree.session_guard.session_guard import SESSION_GUARD_PREFIX
from tests._merge_chain_fixtures import merge_verdict, planned_ticket
from tests._second_opinion_kit import BLOCK
from tests._session_guard_fixtures import Call, ToolCallHarness, drive, guarded_task
from tests.teatree_merge_critic.test_second_opinion import (
    _answers,
    _asks,
    _clear,
    _Keystone,
    _operator_approval,
    _post,
    _pull_request,
)
from tests.teatree_started_tickets.test_agent_brief_fencing import (
    _HEAD,
    _MR,
    _assert_only_fenced,
    _hostile,
    _prepared,
    _task,
)


@pytest.fixture
def overlay():
    return get_overlay("t3-teatree")


@pytest.fixture
def without(overlay, monkeypatch: pytest.MonkeyPatch):
    def remove(attribute: str) -> None:
        monkeypatch.setattr(overlay, attribute, None)

    return remove


def _ticket(**extra: object) -> Ticket:
    ticket = planned_ticket(Ticket.State.NOT_STARTED)
    Ticket.objects.filter(pk=ticket.pk).update(extra=extra)
    ticket.refresh_from_db()
    return ticket


def _no_fences(text: str) -> None:
    assert "<<<UNTRUSTED" not in text
    assert "<<<END" not in text


@pytest.mark.django_db
class TestTheTaskPromptFencesWhatItQuotes:
    def test_0599_the_prompt_and_the_system_context_are_built_in_one_fenced_run(self, tmp_path: Path) -> None:
        task = _task(_ticket(issue_title=_hostile("TITLE")), "coding")

        prompt, system = _prepared(task, tmp_path)

        recorded = AgentRunProvenance.objects.get(task=task)
        assert set(re.findall(r"<<<(?:UNTRUSTED|END) ([0-9a-f]{16})", prompt + system)) == {recorded.run_token}

    def test_0599_without_the_hook_the_brief_is_built_as_core_builds_it(self, tmp_path: Path, without) -> None:
        without("untrusted_text")
        task = _task(_ticket(issue_title=_hostile("TITLE")), "coding")

        prompt, system = _prepared(task, tmp_path)

        assert not AgentRunProvenance.objects.filter(task=task).exists()
        _no_fences(prompt + system)
        assert STANDING_LINE not in system

    def test_0600_a_ticket_title_and_labels_are_fenced(self) -> None:
        task = _task(_ticket(issue_title=_hostile("TITLE"), labels=[_hostile("LABEL")]), "coding")

        text = "\n".join(_task_header_lines(task, task.ticket.extra))

        _assert_only_fenced(text, "INJECT-TITLE", "ticket title")
        _assert_only_fenced(text, "INJECT-LABEL", "ticket labels")

    def test_0600_without_the_hook_they_are_plain_lines(self, without) -> None:
        without("untrusted_text")
        task = _task(_ticket(issue_title="T", labels=["a", "b"]), "coding")

        lines = _task_header_lines(task, task.ticket.extra)

        assert "Title: T" in lines
        assert "Labels: a, b" in lines

    def test_0601_the_ticket_context_is_fenced(self) -> None:
        ticket = _ticket()
        Ticket.objects.filter(pk=ticket.pk).update(context=_hostile("CONTEXT"))
        ticket.refresh_from_db()

        _assert_only_fenced("\n".join(_ticket_context_lines(ticket)), "INJECT-CONTEXT", "ticket context")

    def test_0601_without_the_hook_the_bounded_lines_are_plain(self, without) -> None:
        without("untrusted_text")
        ticket = _ticket()
        Ticket.objects.filter(pk=ticket.pk).update(context="first\nsecond")
        ticket.refresh_from_db()

        lines = _ticket_context_lines(ticket)

        assert lines[-2:] == ["first", "second"]

    def test_0602_a_pull_request_title_is_fenced(self) -> None:
        extra = {"prs": {"1": {"url": _MR, "title": _hostile("PRTITLE"), "draft": False}}}

        _assert_only_fenced("\n".join(_format_pr_context(extra)), "INJECT-PRTITLE", "pull request title")

    def test_0602_without_the_hook_the_title_is_an_indented_line(self, without) -> None:
        without("untrusted_text")

        lines = _format_pr_context({"prs": {"1": {"url": _MR, "title": "A title"}}})

        assert lines[-1] == "    A title"

    def test_0603_an_inbound_slack_message_is_fenced(self) -> None:
        task = _task(_ticket(slack_answer={"slack_ts": "1.2", "question": _hostile("SLACK")}), "answering")

        _assert_only_fenced("\n".join(answering_phase_lines(task)), "INJECT-SLACK", "inbound slack message")

    def test_0603_without_the_hook_the_core_message_block_remains(self, without) -> None:
        without("untrusted_text")
        task = _task(_ticket(slack_answer={"slack_ts": "1.2", "question": "hello"}), "answering")

        assert unfenced("THREAD MESSAGE", "\n".join(answering_phase_lines(task))) == ["hello"]

    def test_0604_the_intake_survey_is_fenced(self) -> None:
        task = _task(_ticket(), "planning")
        LandscapeArtifact.objects.create(ticket=task.ticket, survey={"note": _hostile("SURVEY")})

        _assert_only_fenced(intake_survey_json(task), "INJECT-SURVEY", "intake landscape survey")

    def test_0604_without_the_hook_it_is_the_bare_json(self, without) -> None:
        without("untrusted_text")
        task = _task(_ticket(), "planning")
        LandscapeArtifact.objects.create(ticket=task.ticket, survey={"note": "n"})

        assert intake_survey_json(task) == '{"note": "n"}'

    def test_0605_the_parent_result_is_fenced(self) -> None:
        ticket = _ticket()
        parent = _task(ticket, "coding")
        TaskAttempt.objects.create(task=parent, exit_code=0, result={"summary": _hostile("PARENT")})

        _assert_only_fenced(
            _parent_result_summary(_task(ticket, "coding", parent=parent)), "INJECT-PARENT", "parent task result"
        )

    def test_0605_without_the_hook_the_summary_is_the_joined_parts(self, without) -> None:
        without("parent_result_brief")
        ticket = _ticket()
        parent = _task(ticket, "coding")
        TaskAttempt.objects.create(task=parent, exit_code=0, result={"summary": "did it", "next_steps": ["a"]})

        summary = _parent_result_summary(_task(ticket, "coding", parent=parent))

        assert summary == "Summary: did it\nNext steps: a"

    def test_0606_the_system_context_says_fenced_text_is_data_and_defers_the_survey_fence(self) -> None:
        task = _task(_ticket(), "planning")
        LandscapeArtifact.objects.create(ticket=task.ticket, survey={"note": _hostile("SURVEY")})

        context = build_system_context(task, skills=[])

        assert context.splitlines()[1] == STANDING_LINE
        assert "(the fenced intake landscape survey follows the token line below)" in context
        assert re.search(r"<<<UNTRUSTED [0-9a-f]{16} source=", context).start() > context.index(f"Task ID: {task.pk}")

    def test_0606_without_the_hook_the_context_has_no_standing_line_and_keeps_the_survey_in_its_phase_block(
        self, without
    ) -> None:
        without("untrusted_text")
        task = _task(_ticket(), "planning")
        LandscapeArtifact.objects.create(ticket=task.ticket, survey={"note": "n"})

        context = build_system_context(task, skills=[])

        assert STANDING_LINE not in context
        assert "follows the token line" not in context
        assert '{"note": "n"}' in context.partition(f"Task ID: {task.pk}")[0]

    def test_0607_without_the_hook_the_system_prompt_is_the_spec_s(self, without) -> None:
        without("untrusted_text")

        assert (
            _clean_room_options(OneShotSpec(system_prompt="Answer in one word.")).system_prompt == "Answer in one word."
        )

    def test_0608_a_refused_envelope_is_quoted_fenced(self) -> None:
        note = refused_envelope_instruction(_hostile("REFUSAL"))

        _assert_only_fenced(note, "INJECT-REFUSAL", "envelope refusal")

    def test_0608_without_the_hook_the_refusal_sits_in_brackets(self, without) -> None:
        without("untrusted_text")

        assert refused_envelope_instruction("no keys") == (
            "your last run's result envelope was refused (no keys) — re-emit the complete envelope "
            "with exactly those keys corrected, as the last thing you write, plain JSON, nothing after it."
        )


@pytest.mark.django_db
class TestAColdReviewGetsTheMakersStructuredResultAndNoTicketContext:
    @staticmethod
    def _reviewing_task_with_context() -> Task:
        ticket = _ticket()
        Ticket.objects.filter(pk=ticket.pk).update(context="DURABLE-NOTE")
        ticket.refresh_from_db()
        return _task(ticket, "reviewing")

    def test_0609_the_prompt_carries_no_ticket_context(self) -> None:
        prompt = build_task_prompt(self._reviewing_task_with_context(), skills=[])

        assert "DURABLE-NOTE" not in prompt

    def test_0609_without_the_hook_the_ticket_context_is_kept(self, without) -> None:
        without("cold_review")

        prompt = build_task_prompt(self._reviewing_task_with_context(), skills=[])

        assert "DURABLE-NOTE" in prompt

    @staticmethod
    def _handoff_to(phase: str) -> dict:
        ticket = _ticket()
        parent = _task(ticket, "coding")
        TaskAttempt.objects.create(
            task=parent,
            exit_code=0,
            artifact_path="/tmp/maker.json",
            result={"summary": "MAKER-SAYS-SHIP", "files_modified": [{"path": "a.py", "action": "modified"}]},
        )
        return _handoff_payload(_task(ticket, phase, parent=parent))

    def test_0610_a_cold_review_handoff_carries_the_structured_result_only(self) -> None:
        payload = self._handoff_to("reviewing")

        assert payload["result"] == {"files_modified": [{"path": "a.py", "action": "modified"}]}
        assert payload["artifact_path"] == ""

    def test_0610_without_the_hook_the_handoff_is_the_attempt_as_recorded(self, without) -> None:
        without("cold_review")

        payload = self._handoff_to("reviewing")

        assert payload["result"]["summary"] == "MAKER-SAYS-SHIP"
        assert payload["artifact_path"] == "/tmp/maker.json"


@pytest.mark.django_db(transaction=True)
class TestADispatchRunsUnderTheSessionGuard:
    def test_0611_an_unreadable_registry_stops_the_dispatch_before_any_call_runs(self) -> None:
        harness = ToolCallHarness([Call("Bash", {"command": "echo hi"})], hooked=True)

        with _registry_unreadable_for("0611"), pytest.raises(ImproperlyConfigured):
            drive(guarded_task(), harness)


@pytest.mark.django_db
class TestARoundHandoffReadsTheGuardAndFencesProgress:
    @staticmethod
    def _record(handoff: str, text: str = "so far so good") -> tuple[Task, TaskAttempt]:
        task = _task(planned_ticket(Ticket.State.NOT_STARTED), "coding")
        task.claim(claimed_by="round-test", claimed_by_session="round-test")
        outcome = HarnessOutcome(agent_text=text, result_message=None, stuck_reason=None, round_handoff=handoff)
        attempt = record_round_handoff(task, outcome, usage=AttemptUsage())
        task.refresh_from_db()
        return task, attempt

    def test_0612_a_guard_stop_is_recorded_as_input_needed_with_the_guard_as_the_reason(self) -> None:
        _, attempt = self._record(f"{SESSION_GUARD_PREFIX}this run touched a decoy credential")

        assert attempt.result["needs_user_input"] is True
        assert "The admin has been asked" in attempt.result["user_input_reason"]

    def test_0612_a_guard_stop_is_never_read_as_an_outage(self) -> None:
        _, attempt = self._record(f"{SESSION_GUARD_PREFIX}this run touched a decoy credential")

        assert not (attempt.error or "").startswith("outage_death: ")
        assert attempt.result["needs_user_input"] is True

    def test_0612_a_round_ceiling_fences_the_prior_progress(self) -> None:
        task, _ = self._record("work ceiling", _hostile("PROGRESS"))

        _assert_only_fenced(task.execution_reason, "INJECT-PROGRESS", "prior round progress")

    def test_0612_without_the_hooks_a_guard_stop_is_a_round_ceiling_and_the_progress_is_plain(self, without) -> None:
        without("session_guard")
        without("untrusted_text")

        task, attempt = self._record(f"{SESSION_GUARD_PREFIX}some reason", "plain progress")

        assert task.status == Task.Status.PENDING
        assert "needs_user_input" not in (attempt.result or {})
        assert "stopped at Session guard: some reason. Its last progress: plain progress" in task.execution_reason


@pytest.mark.django_db
class TestAReviewDiffReachesTheReviewerFenced:
    def _lines(self) -> str:
        task = _task(_ticket(), "reviewing")
        with patch("teatree.agents.dispatch_preflight._resolve_branch_diff", return_value="+one\n"):
            return "\n".join(review_diff_brief_lines(task))

    def test_0613_the_diff_is_fenced_verbatim_with_its_own_code_fence_inside(self) -> None:
        _assert_only_fenced(self._lines(), "+one", "branch diff under review")

    def test_0613_without_the_hook_the_diff_sits_in_a_plain_code_fence(self, without) -> None:
        without("untrusted_text")

        text = self._lines()

        _no_fences(text)
        assert text.endswith("```diff\n+one\n\n```")


@pytest.mark.django_db(transaction=True)
class TestAnActionOfHighImpactNeedsACleanRoomSecondOpinion:
    def test_0614_a_block_holds_the_keystone_merge_before_the_forge_is_asked(self) -> None:
        with _Keystone() as keystone, _asks(_answers(BLOCK)), pytest.raises(MergePreconditionError):
            keystone.merge_it(_clear())

        keystone.merge.assert_not_called()

    def test_0614_without_the_hook_the_merge_goes_ahead_and_no_model_is_asked(self, without) -> None:
        without("second_opinion")
        model = _answers(BLOCK)

        with _Keystone() as keystone, _asks(model):
            keystone.merge_it(_clear())

        keystone.merge.assert_called_once()
        model.assert_not_called()

    def test_0616_a_block_refuses_a_public_post_before_it_publishes(self) -> None:
        _pull_request()

        with _asks(_answers(BLOCK)), pytest.raises(OnBehalfPostBlockedError, match="the second opinion holds"):
            _post("post_comment", "acme/app!7")

    def test_0616_without_the_hook_the_post_is_published_and_no_model_is_asked(self, without) -> None:
        without("second_opinion")
        _pull_request()
        model = _answers(BLOCK)

        with _asks(model):
            published = _post("post_comment", "acme/app!7")

        published.assert_called_once()
        model.assert_not_called()

    def test_1121_a_block_refuses_an_approval_through_the_requesters_grant(self) -> None:
        with _asks(_answers(BLOCK)):
            (message, code), post_status = _operator_approval()

        assert code == 1
        assert "the second opinion holds approve" in message
        post_status.assert_not_called()

    def test_1121_without_the_hook_the_approval_goes_out_and_no_model_is_asked(self, without) -> None:
        without("second_opinion")
        model = _answers(BLOCK)

        with _asks(model):
            (_, code), post_status = _operator_approval()

        assert code == 0
        post_status.assert_called_once()
        model.assert_not_called()


@pytest.mark.django_db
class TestThePriorMergeCriticFindingsReachTheCoderFenced:
    def _brief(self) -> str:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        merge_verdict(ticket, _HEAD, test_value=f"FAIL: {_hostile('CITATION')}")
        return "\n".join(round_brief_lines(_task(ticket, "coding")))

    def test_0618_the_findings_are_fenced(self) -> None:
        _assert_only_fenced(self._brief(), "INJECT-CITATION", "prior merge critic findings")

    def test_0618_without_the_hook_they_are_listed_as_core_lists_them(self, without) -> None:
        without("untrusted_text")

        brief = self._brief()

        _no_fences(brief)
        assert "  - test_value: fail; " in brief


UNREADABLE = "overlay registry is unreadable"


_FOLDED_TARGETS = {
    "0599": "teatree.agents.runner_preparation._brief",
    "0600": "teatree.agents.prompt._task_header_lines",
    "0601": "teatree.agents.prompt._ticket_context_lines",
    "0602": "teatree.agents.prompt._format_pr_context",
    "0603": "teatree.agents.answering_phase_block._thread_context_lines",
    "0604": "teatree.agents.phase_blocks.intake_survey_json",
    "0605": "teatree.agents.prompt._parent_result_summary",
    "0606": "teatree.agents.prompt._render_system_context",
    "0607": "teatree.agents.one_shot._clean_room_options",
    "0608": "teatree.agents.envelope_contract.refused_envelope_instruction",
    "0609": "teatree.agents.prompt.build_task_prompt",
    "0610": "teatree.agents.phase_handoff._handoff_payload",
    "0611": "teatree.agents.runner_heartbeat.drive_with_heartbeat",
    "0612": "teatree.agents.runner_outcomes.record_round_handoff",
    "0613": "teatree.agents.dispatch_preflight.review_diff_brief_lines",
    "0614": "teatree.core.merge.execution._merge_ticket_pr_inner",
    "0616": "teatree.core.on_behalf_gate_recorded.require_on_behalf_approval",
    "0618": "teatree.agents.dispatch_preflight.round_brief_lines",
    "1121": "teatree.cli.review.operator_approval.publish_operator_approval",
}


@contextmanager
def _registry_unreadable_for(patch_id: str):
    """The registry fails for the lookup made inside that one folded function only, so a sibling cannot make its raise look like it."""
    target = _FOLDED_TARGETS[patch_id]
    function = next(part for part in reversed(target.split(".")) if part not in {"__wrapped__", "__func__", "fget"})
    real = get_all_overlays

    def answer() -> dict:
        frame = sys._getframe(1)
        while frame is not None and not (
            frame.f_code.co_name == function and target.startswith(f"{frame.f_globals.get('__name__', '')}.")
        ):
            frame = frame.f_back
        if frame is not None:
            msg = "broken"
            raise ImproperlyConfigured(msg)
        return real()

    # A module that bound the lookup at import keeps its own name for it, which has to answer as the loader does.
    module = sys.modules.get(target.rsplit(".", 1)[0])
    bound = module is not None and "get_all_overlays" in vars(module)
    with patch("teatree.core.overlay_loader.get_all_overlays", side_effect=answer):
        if not bound:
            yield
            return
        with patch.object(module, "get_all_overlays", side_effect=answer):
            yield


def _site_0599(tmp_path: Path) -> Callable[[], object]:
    task = _task(_ticket(issue_title=_hostile("TITLE")), "coding")
    return lambda: _prepared(task, tmp_path)


def _site_0600(_: Path) -> Callable[[], object]:
    task = _task(_ticket(issue_title="T"), "coding")
    return lambda: _task_header_lines(task, task.ticket.extra)


def _site_0601(_: Path) -> Callable[[], object]:
    ticket = _ticket()
    return lambda: _ticket_context_lines(ticket)


def _site_0602(_: Path) -> Callable[[], object]:
    extra = {"prs": {"1": {"url": _MR, "title": "A title", "draft": False}}}
    return lambda: _format_pr_context(extra)


def _site_0603(_: Path) -> Callable[[], object]:
    task = _task(_ticket(slack_answer={"slack_ts": "1.2", "question": "hello"}), "answering")
    return lambda: answering_phase_lines(task)


def _site_0604(_: Path) -> Callable[[], object]:
    task = _task(_ticket(), "planning")
    LandscapeArtifact.objects.create(ticket=task.ticket, survey={"note": "n"})
    return lambda: intake_survey_json(task)


def _site_0605(_: Path) -> Callable[[], object]:
    ticket = _ticket()
    parent = _task(ticket, "coding")
    TaskAttempt.objects.create(task=parent, exit_code=0, result={"summary": "did it"})
    child = _task(ticket, "coding", parent=parent)
    return lambda: _parent_result_summary(child)


def _site_0606(_: Path) -> Callable[[], object]:
    task = _task(_ticket(), "planning")
    return lambda: build_system_context(task, skills=[])


def _site_0607(_: Path) -> Callable[[], object]:
    return lambda: _clean_room_options(OneShotSpec(system_prompt="Answer in one word."))


def _site_0608(_: Path) -> Callable[[], object]:
    return lambda: refused_envelope_instruction("no keys")


def _site_0609(_: Path) -> Callable[[], object]:
    task = _task(_ticket(), "reviewing")
    return lambda: build_task_prompt(task, skills=[])


def _site_0610(_: Path) -> Callable[[], object]:
    ticket = _ticket()
    parent = _task(ticket, "coding")
    TaskAttempt.objects.create(task=parent, exit_code=0, result={"summary": "MAKER"})
    child = _task(ticket, "reviewing", parent=parent)
    return lambda: _handoff_payload(child)


def _site_0612(_: Path) -> Callable[[], object]:
    task = _task(planned_ticket(Ticket.State.NOT_STARTED), "coding")
    task.claim(claimed_by="round-test", claimed_by_session="round-test")
    outcome = HarnessOutcome(
        agent_text="progress", result_message=None, stuck_reason=None, round_handoff="work ceiling"
    )
    return lambda: record_round_handoff(task, outcome, usage=AttemptUsage())


def _site_0613(_: Path) -> Callable[[], object]:
    task = _task(_ticket(), "reviewing")

    def lines() -> str:
        with patch("teatree.agents.dispatch_preflight._resolve_branch_diff", return_value="+one\n"):
            return "\n".join(review_diff_brief_lines(task))

    return lines


def _site_0618(_: Path) -> Callable[[], object]:
    ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
    merge_verdict(ticket, _HEAD, test_value="FAIL: x")
    task = _task(ticket, "coding")
    return lambda: round_brief_lines(task)


FENCING_SITES = {
    "0599": _site_0599,
    "0600": _site_0600,
    "0601": _site_0601,
    "0602": _site_0602,
    "0603": _site_0603,
    "0604": _site_0604,
    "0605": _site_0605,
    "0606": _site_0606,
    "0607": _site_0607,
    "0608": _site_0608,
    "0609": _site_0609,
    "0610": _site_0610,
    "0612": _site_0612,
    "0613": _site_0613,
    "0618": _site_0618,
}


@pytest.mark.django_db
class TestAnUnreadableOverlayRegistryLeavesNothingUnfenced:
    @pytest.mark.parametrize("name", FENCING_SITES)
    def test_the_site_raises_instead_of_falling_back_to_the_unfenced_core_text(self, name: str, tmp_path: Path) -> None:
        act = FENCING_SITES[name](tmp_path)

        with _registry_unreadable_for(name), pytest.raises(ImproperlyConfigured):
            act()


@pytest.mark.django_db(transaction=True)
class TestAnUnreadableOverlayRegistryHoldsTheSecondOpinionGates:
    def test_0614_the_keystone_merge_is_refused_with_the_merge_preconditions_error(self) -> None:
        with (
            _Keystone() as keystone,
            _registry_unreadable_for("0614"),
            pytest.raises(MergePreconditionError, match=UNREADABLE),
        ):
            keystone.merge_it(_clear())

        keystone.merge.assert_not_called()

    def test_0616_a_public_post_is_refused_with_the_on_behalf_blocked_error(self) -> None:
        _pull_request()

        with _registry_unreadable_for("0616"), pytest.raises(OnBehalfPostBlockedError, match=UNREADABLE):
            _post("post_comment", "acme/app!7")

    def test_0616_a_draft_is_still_saved_because_the_posture_check_comes_before_the_lookup(self) -> None:
        _pull_request()

        with _registry_unreadable_for("0616"):
            published = _post("post_draft_note", "acme/app!7", OnBehalfVerdict.AUTO_DRAFT)

        published.assert_called_once()

    def test_1121_an_approval_through_the_requesters_grant_is_refused_in_the_message_and_code_shape(self) -> None:
        with _registry_unreadable_for("1121"):
            (message, code), post_status = _operator_approval()

        assert code == 1
        assert UNREADABLE in message
        post_status.assert_not_called()
