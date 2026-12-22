import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.fix_round_decision import round_bound
from teatree.core.models import PullRequest, RedMrFixAttempt, Task, Ticket
from teatree.core.models.plan_decision import has_plan_decision, irrelevance_of, plan_missing_refusal
from teatree.core.models.review_verdict import HeadVerdictState
from teatree.forge_client.gitlab_merge_request import MergeRequestUnreadableError
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.my_prs import MyPrsScanner
from teatree.ops.models import ForgeWrite
from teatree.types import RawAPIDict
from tests._overlay_hooks import StubOverlay, hooked
from tests._owner_aliases import register_owner_aliases
from tests._source_activity_kit import declare_factory_logins
from tests.teatree_core.merge.overlap_helpers import RecordingForge, make_three_heads

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

OWNER = "the-owner"
FACTORY_LOGIN = "Factory-Agent"
SLUG = "example-group/tooling/billingapi"
MR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/97"
GITHUB_URL = "https://github.com/souliane/teatree/pull/97"
OLD_HEAD = "a" * 40
NEW_HEAD = "b" * 40
FINDINGS = "my_pr.findings_to_fix"


def _note(note_id: int, login: str, *, body: str = "please fix", author_type: str = "", **flags: bool) -> RawAPIDict:
    author: RawAPIDict = {"username": login, **({"bot": True} if flags.pop("bot", False) else {})}
    if author_type:
        author["type"] = author_type
    return {
        "id": note_id,
        "author": author,
        "body": body,
        "system": False,
        "resolvable": True,
        "resolved": False,
        **flags,
    }


def _thread(*notes: RawAPIDict) -> RawAPIDict:
    return {"id": f"thread-{notes[0]['id']}", "individual_note": len(notes) == 1, "notes": list(notes)}


def _merge_request(
    *, url: str = MR_URL, head: str = OLD_HEAD, notes: int = 5, pipeline: str = "success", author: str = FACTORY_LOGIN
) -> RawAPIDict:
    return {
        "iid": 97,
        "title": "feat(adapter): read the price list",
        "web_url": url,
        "sha": head,
        "head_pipeline": {"status": pipeline},
        "author": {"username": author},
        "labels": [],
        "user_notes_count": notes,
    }


@dataclass(slots=True)
class _Forge:
    merge_request: RawAPIDict = field(default_factory=_merge_request)
    discussions: list[RawAPIDict] = field(default_factory=list)
    unreadable: bool = False
    discussion_reads: int = 0
    forge: str = "gitlab"

    def current_user(self) -> str:
        return OWNER

    def get_repo(self, *, repo: str) -> RawAPIDict:
        del repo
        return {"id": 1}

    def list_my_prs(self, *, author: str, updated_after: str | None = None) -> list[RawAPIDict]:
        del author, updated_after
        return [self.merge_request]

    def list_pr_discussions(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        del repo, pr_iid
        self.discussion_reads += 1
        if self.unreadable:
            msg = "the forge did not answer"
            raise ConnectionError(msg)
        return self.discussions


class _Verdict:
    def __init__(self, state: HeadVerdictState) -> None:
        self.state = state

    def state_for(self, *, url: str, head_sha: str) -> HeadVerdictState:
        del url, head_sha
        return self.state


class _PollCase(TestCase):
    def setUp(self) -> None:
        declare_factory_logins(self, {"gitlab.com": [FACTORY_LOGIN]})
        register_owner_aliases(OWNER)
        self.forge = _Forge()
        self.enterContext(
            patch("teatree.loop.fix_dispatch._live_head", side_effect=lambda _url: str(self.forge.merge_request["sha"]))
        )
        self.ticket = Ticket.objects.create(
            issue_url=MR_URL, overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED
        )
        PullRequest.objects.record_opened(ticket=self.ticket, url=MR_URL)

    def scan(self, *, verdict: HeadVerdictState | None = None) -> list[ScanSignal]:
        scanner = MyPrsScanner(
            host=cast("CodeHostBackend", self.forge),
            identities=(OWNER,),
            host_origin="https://gitlab.com",
            verdict_reader=None if verdict is None else _Verdict(verdict),
        )
        return scanner.scan()

    def poll(self, *, verdict: HeadVerdictState | None = None) -> tuple[list[ScanSignal], list[Task]]:
        signals = self.scan(verdict=verdict)
        with patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=None):
            return signals, persist_agent_actions(dispatch(signals))

    def kinds(self) -> list[str]:
        return [signal.kind for signal in self.poll()[0]]

    def finish_open_work(self) -> None:
        Task.objects.update(status=Task.Status.COMPLETED)

    def fix_rows(self) -> int:
        claims = RedMrFixAttempt.objects.filter(kind=RedMrFixAttempt.Kind.REVIEW_FINDINGS, head_sha__startswith="~")
        return claims.count()


class TestOnlyTheFactorysOwnNotesAreNoFindings(_PollCase):
    def factory_threads(self) -> list[RawAPIDict]:
        ForgeWrite.objects.create(
            method="POST",
            kind="note",
            item_kind="mr",
            item_iid=97,
            project_path=SLUG,
            status=ForgeWrite.Status.LANDED,
            url=f"{MR_URL}#note_5006",
        )
        return [_thread(_note(5005, "factory-agent")), _thread(_note(5006, OWNER))]

    def test_the_factorys_notes_raise_no_fix_over_polls_a_new_head_and_a_fresh_scanner(self) -> None:
        self.forge.discussions = self.factory_threads()

        for head in (OLD_HEAD, OLD_HEAD, OLD_HEAD, NEW_HEAD):
            self.forge.merge_request = _merge_request(head=head, notes=2)
            signals, tasks = self.poll()

            assert [signal.kind for signal in signals] == ["my_pr.open"]
            assert tasks == []

        assert self.fix_rows() == 0
        assert Task.objects.count() == 0

    def test_a_system_note_and_the_factorys_markers_are_no_findings_either(self) -> None:
        self.forge.discussions = [
            _thread(_note(5101, OWNER, system=True, body="added 1 commit")),
            _thread(_note(5102, OWNER, body="<!-- factory-merge-gates -->\nMerge gates at `c0ffee12`")),
            _thread(_note(5103, "a-reviewer", body="verdict\n<!-- teatree-review-verdict: head=abc -->")),
            _thread(_note(5104, "a-reviewer", body="[gate:merge] held")),
        ]

        assert self.kinds() == ["my_pr.open"]

    def test_a_thread_the_factory_answered_last_is_no_finding(self) -> None:
        self.forge.discussions = [_thread(_note(5201, "a-colleague"), _note(5202, FACTORY_LOGIN))]

        assert self.kinds() == ["my_pr.open"]

    def test_a_resolved_thread_of_a_person_is_no_finding(self) -> None:
        self.forge.discussions = [_thread(_note(5301, "a-colleague", resolved=True))]

        assert self.kinds() == ["my_pr.open"]


class TestAColleaguesBotStartsARoundAsAPersonDoes(_PollCase):
    def test_every_bot_account_shape_is_a_finding_and_together_they_raise_one_round(self) -> None:
        self.forge.discussions = [
            _thread(_note(5401, "Example-Factory-Bot")),
            _thread(_note(5402, "project_123_bot_ab12")),
            _thread(_note(5403, "svc-reviewer", bot=True)),
            _thread(_note(5404, "ExampleCodeReviewBot")),
            _thread(_note(5405, "github-actions[bot]")),
            _thread(_note(5406, "a-reviewer", author_type="bot")),
        ]

        signals, tasks = self.poll()

        assert [signal.kind for signal in signals] == [FINDINGS]
        assert signals[0].payload["draft_count"] == 6
        assert len(tasks) == 1


class TestAPersonsNoteRaisesOneFixPerNote(_PollCase):
    def test_one_note_gives_one_task_however_it_is_polled(self) -> None:
        self.forge.discussions = [_thread(_note(6001, "a-colleague"))]

        signals, tasks = self.poll()
        assert [signal.kind for signal in signals] == [FINDINGS]
        assert len(tasks) == 1

        for head in (OLD_HEAD, NEW_HEAD, NEW_HEAD):
            self.forge.merge_request = _merge_request(head=head)
            self.finish_open_work()
            assert self.poll()[1] == []

        assert self.fix_rows() == 1
        assert Task.objects.count() == 1

    def test_a_second_note_gives_exactly_one_more_task(self) -> None:
        self.forge.discussions = [_thread(_note(6101, "a-colleague"))]
        self.poll()
        self.finish_open_work()
        self.forge.discussions = [_thread(_note(6101, "a-colleague")), _thread(_note(6102, "a-colleague"))]

        assert len(self.poll()[1]) == 1
        self.finish_open_work()
        assert self.poll()[1] == []
        assert self.fix_rows() == 2

    def test_a_reply_after_the_factory_answered_reopens_the_thread_once(self) -> None:
        self.forge.discussions = [_thread(_note(6201, "a-colleague"))]
        self.poll()
        self.finish_open_work()
        self.forge.discussions = [_thread(_note(6201, "a-colleague"), _note(6202, FACTORY_LOGIN))]
        assert self.poll()[1] == []
        self.forge.discussions = [
            _thread(_note(6201, "a-colleague"), _note(6202, FACTORY_LOGIN), _note(6203, "a-colleague"))
        ]

        assert len(self.poll()[1]) == 1
        self.finish_open_work()
        assert self.poll()[1] == []

    def test_resolving_the_newest_thread_is_no_new_activity(self) -> None:
        self.forge.discussions = [_thread(_note(6301, "a-colleague")), _thread(_note(6302, "a-colleague"))]
        self.poll()
        self.finish_open_work()
        self.forge.discussions = [
            _thread(_note(6301, "a-colleague")),
            _thread(_note(6302, "a-colleague", resolved=True)),
        ]
        self.forge.merge_request = _merge_request(head=NEW_HEAD)

        assert self.poll()[1] == []

    def test_a_comment_that_cannot_be_resolved_such_as_an_approve_summary_is_no_finding(self) -> None:
        self.forge.discussions = [
            _thread(_note(6401, "a-colleague", resolvable=False, body="Verdict: APPROVE")),
            _thread(_note(6402, "a-colleague", resolvable=False), _note(6403, "a-colleague", resolvable=False)),
        ]

        assert self.kinds() == ["my_pr.open"]

    def test_the_task_count_is_the_number_of_open_threads_a_person_spoke_last_in(self) -> None:
        self.forge.discussions = [
            _thread(_note(6501, "a-colleague")),
            _thread(_note(6502, FACTORY_LOGIN)),
            _thread(_note(6503, "a-colleague")),
        ]

        [signal] = self.poll()[0]

        assert signal.payload["draft_count"] == 2
        assert "2 unresolved review findings" in signal.summary


class TestABotThatReviewsEveryPushStopsStartingRoundsAtTheBound(_PollCase):
    def push_and_review(self, head: str, note_id: int) -> int:
        self.forge.merge_request = _merge_request(head=head)
        self.forge.discussions.append(_thread(_note(note_id, "review-helper-bot")))
        tasks = self.poll()[1]
        self.finish_open_work()
        return len(tasks)

    def test_rounds_stop_at_the_bound_until_a_push_moves_the_head_past_the_stop(self) -> None:
        bound = round_bound()
        heads = [f"{index:040x}" for index in range(1, bound + 3)]

        started = [self.push_and_review(head, 7500 + index) for index, head in enumerate(heads[: bound + 1])]
        again_on_the_stopped_head = self.push_and_review(heads[bound], 7600)
        after_a_push = self.push_and_review(heads[bound + 1], 7700)

        assert started == [1] * bound + [0]
        assert again_on_the_stopped_head == 0
        assert after_a_push == 1


class TestTheReviewVerdictKeepsItsHeadKey(_PollCase):
    def test_a_hold_at_the_head_with_only_the_factorys_notes_raises_one_fix_round_per_head(self) -> None:
        self.forge.discussions = [_thread(_note(7001, FACTORY_LOGIN))]

        signals, tasks = self.poll(verdict=HeadVerdictState.HOLD)
        assert [signal.kind for signal in signals] == [FINDINGS]
        assert len(tasks) == 1
        self.finish_open_work()
        assert self.poll(verdict=HeadVerdictState.HOLD)[1] == []

        self.forge.merge_request = _merge_request(head=NEW_HEAD)
        assert len(self.poll(verdict=HeadVerdictState.HOLD)[1]) == 1
        assert list(RedMrFixAttempt.objects.values_list("head_sha", flat=True).order_by("pk")) == [OLD_HEAD, NEW_HEAD]

    def test_a_merge_safe_verdict_silences_a_persons_note_at_that_head_as_before(self) -> None:
        self.forge.discussions = [_thread(_note(7201, "a-colleague"))]

        assert self.poll(verdict=HeadVerdictState.MERGE_SAFE)[0][0].kind == "my_pr.open"


class TestOtherCausesAndHostsKeepTheirPaths(_PollCase):
    def test_a_red_pipeline_still_raises_one_failed_task_per_own_head(self) -> None:
        for head in (OLD_HEAD, OLD_HEAD, NEW_HEAD):
            self.forge.merge_request = _merge_request(head=head, pipeline="failed")
            signals, _ = self.poll()
            assert [signal.kind for signal in signals] == ["my_pr.failed"]
            self.finish_open_work()

        assert list(RedMrFixAttempt.objects.values_list("head_sha", "kind").order_by("pk")) == [
            (OLD_HEAD, RedMrFixAttempt.Kind.CI_RED),
            (NEW_HEAD, RedMrFixAttempt.Kind.CI_RED),
        ]

    def test_a_pull_request_on_another_host_keeps_the_raw_note_count(self) -> None:
        self.forge.forge = "github"
        self.forge.merge_request = _merge_request(url=GITHUB_URL, notes=3, author=OWNER)

        [signal] = self.poll()[0]

        assert signal.kind == FINDINGS
        assert signal.payload["draft_count"] == 3
        assert self.forge.discussion_reads == 0

    def test_no_notes_read_no_discussions(self) -> None:
        self.forge.merge_request = _merge_request(notes=0)

        assert self.kinds() == ["my_pr.open"]
        assert self.forge.discussion_reads == 0


class TestAPersonsFactoryMergeRequestIsLeftToThatPerson(_PollCase):
    def test_a_merge_request_a_colleague_wrote_raises_no_finding_however_noted_or_red(self) -> None:
        self.forge.merge_request = _merge_request(author="a-colleague", pipeline="failed")
        self.forge.discussions = [_thread(_note(8101, "a-colleague"))]

        signals, tasks = self.poll()

        assert signals == []
        assert tasks == []
        assert self.forge.discussion_reads == 0


class TestAnUnreadableThreadListFailsClosedAndLoud(_PollCase):
    def test_no_task_is_raised_the_merge_request_is_still_listed_and_the_warning_names_it(self) -> None:
        self.forge.unreadable = True

        with self.assertLogs("teatree.loop.scanners.my_prs", level="WARNING") as logged:
            signals, tasks = self.poll()

        assert [signal.kind for signal in signals] == ["my_pr.open"]
        assert tasks == []
        assert MR_URL in "\n".join(logged.output)

    def test_a_thread_list_that_is_not_whole_raises_no_task_and_names_the_merge_request(self) -> None:
        self.forge.discussions = [_thread(_note(8001, "a-colleague")), {"id": "thread-broken", "notes": [{}]}]

        with self.assertLogs("teatree.loop.scanners.my_prs", level="WARNING") as logged:
            signals, tasks = self.poll()

        assert [signal.kind for signal in signals] == ["my_pr.open"]
        assert tasks == []
        assert MR_URL in "\n".join(logged.output)


class _LiveThreads:
    def __init__(self, forge: _Forge) -> None:
        self.forge = forge

    def discussions(self) -> list[RawAPIDict]:
        return self.forge.discussions


class TestTheFollowUpBriefCarriesTheOpenThreads(_PollCase):
    def brief(self, *, verdict: HeadVerdictState | None = None) -> str:
        live = patch(
            "teatree.source_activity.findings.GitLabMergeRequest.for_url", return_value=_LiveThreads(self.forge)
        )
        with live:
            [task] = self.poll(verdict=verdict)[1]
        return task.execution_reason

    def test_a_persons_open_threads_are_the_whole_scope_with_their_ids_authors_and_words(self) -> None:
        self.forge.discussions = [
            _thread(_note(9001, "BobExample", body="The retry never backs off.")),
            _thread(_note(9002, FACTORY_LOGIN, body="our own note")),
        ]

        brief = self.brief()

        assert "the unresolved review threads on" in brief
        assert "recorded findings and merge-critic items are not" in brief
        assert "discussion thread-9001 (last note by BobExample)" in brief
        assert "The retry never backs off." in brief
        assert "<<<UNTRUSTED" in brief
        assert "thread-9002" not in brief

    def test_a_colleagues_bot_thread_is_in_the_scope_and_the_factorys_own_is_not(self) -> None:
        self.forge.discussions = [
            _thread(_note(9051, "review-helper-bot", body="This query runs once per row.")),
            _thread(_note(9052, FACTORY_LOGIN, body="our own note")),
        ]

        brief = self.brief()

        assert "discussion thread-9051 (last note by review-helper-bot)" in brief
        assert "This query runs once per row." in brief
        assert "thread-9052" not in brief

    def test_a_hold_at_the_head_keeps_the_recorded_findings_in_scope_beside_the_open_threads(self) -> None:
        self.forge.discussions = [_thread(_note(9101, "a-colleague", body="rename this"))]

        brief = self.brief(verdict=HeadVerdictState.HOLD)

        assert "recorded findings via t3 <overlay> review findings" in brief
        assert "recorded findings and merge-critic items are not" not in brief
        assert "discussion thread-9101" in brief

    def test_threads_that_cannot_be_read_tell_the_run_to_read_them_itself(self) -> None:
        self.forge.discussions = [_thread(_note(9201, "a-colleague"))]

        with (
            patch(
                "teatree.source_activity.findings.GitLabMergeRequest.for_url",
                side_effect=MergeRequestUnreadableError(MR_URL, "token"),
            ),
            self.assertLogs("teatree.source_activity.findings", level="WARNING"),
        ):
            [task] = self.poll()[1]

        assert "could not be read here: read them on the merge request first" in task.execution_reason


class _DeclaredRemote:
    def __init__(self, url: str) -> None:
        self.url = url

    @staticmethod
    def repo_project_paths() -> dict[str, str]:
        return {"billingapi": SLUG}

    def repo_clone_url(self, repo_name: str) -> str:
        return self.url if repo_name == "billingapi" else ""


@pytest.mark.real_open_heads
class TestAColleaguesRequestedChangesGetARoundWhereTheRepoHasNoCloneYet(_PollCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        origin, shas = make_three_heads(tmp)
        self.clone_root = tmp / "workspace"
        self.enterContext(patch.dict(os.environ, {"T3_WORKSPACE_DIR": str(self.clone_root)}))
        overlay = hooked(StubOverlay(), _DeclaredRemote(str(origin)))
        self.enterContext(patch("teatree.core.overlay_loader.get_overlay", return_value=overlay))
        open_heads = RecordingForge(
            [{"number": number, "head": {"sha": shas[key]}, "body": ""} for key, number in (("a", 95), ("b", 96))]
            + [{"number": 97, "head": {"sha": shas["c"]}, "body": ""}]
        )
        query = SimpleNamespace(backend=open_heads, live_head_read=lambda: SimpleNamespace(sha=shas["c"]))
        self.enterContext(patch.object(CodeHostQuery, "for_ref", return_value=query))
        self.enterContext(
            patch("teatree.source_activity.findings.GitLabMergeRequest.for_url", return_value=_LiveThreads(self.forge))
        )
        self.forge.merge_request = _merge_request(head=shas["c"])
        self.forge.discussions = [
            _thread(_note(9401, "a-colleague", body="Rename this helper.")),
            _thread(_note(9402, "a-colleague", body="Add a test for the empty case.")),
            _thread(_note(9403, "a-colleague", resolvable=False, body="## Automated code review\n\nREQUEST CHANGES")),
        ]

    def test_one_round_is_queued_on_the_clone_it_made_and_names_both_threads(self) -> None:
        tasks = persist_agent_actions(dispatch(self.scan()))

        self.ticket.refresh_from_db()
        assert [(task.phase, task.ticket_id) for task in tasks] == [("debugging", self.ticket.pk)]
        assert not has_plan_decision(self.ticket)
        assert plan_missing_refusal(self.ticket, phase="debugging", task=tasks[0]) is None
        assert irrelevance_of(tasks[0]) is None
        assert "overlap_refusal" not in self.ticket.extra
        assert (self.clone_root / "billingapi" / ".git").is_dir()
        brief = tasks[0].execution_reason
        assert "discussion thread-9401" in brief
        assert "discussion thread-9402" in brief
        assert "thread-9403" not in brief

        self.finish_open_work()
        assert persist_agent_actions(dispatch(self.scan())) == []

    def test_a_remote_that_cannot_be_cloned_queues_nothing_and_says_why(self) -> None:
        with patch(
            "teatree.core.overlay_loader.get_overlay",
            return_value=hooked(StubOverlay(), _DeclaredRemote(str(self.clone_root.parent / "gone"))),
        ):
            tasks = persist_agent_actions(dispatch(self.scan()))

        self.ticket.refresh_from_db()
        assert tasks == []
        assert "clone of billingapi from" in self.ticket.extra["overlap_refusal"]
        assert not (self.clone_root / "billingapi").exists()
