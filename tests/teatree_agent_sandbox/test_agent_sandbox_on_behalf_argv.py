"""The worker issues a CLEAR for an admin's coordinator only over a review that was recorded as passed at that commit."""

import pytest
from typer.testing import CliRunner

from teatree.agent_sandbox.on_behalf_argv import NotTheRunsToSetError, worker_argv
from teatree.agent_sandbox.t3_routes import classify
from teatree.cli import app
from teatree.core.models import OnBehalfApproval, PendingChatInjection, ReviewVerdict, Session, Task, Ticket
from teatree.core.models.asker import asker_stamp
from teatree.types import AskerLevel

pytestmark = pytest.mark.django_db

_SLUG = "org/repo"
_HEAD = "a" * 40
_OTHER_HEAD = "b" * 40
_CLEAR = ["teatree", "ticket", "clear", "2664", _SLUG]
_MISSING = (
    f"t3 ticket clear: the merge_safe review verdict of {_SLUG} 2664 at {_HEAD} is missing or under a standing hold"
)


def _record(verdict: str, reviewer: str, *, head: str = _HEAD) -> None:
    ReviewVerdict.record(pr_id=2664, slug=_SLUG, reviewed_sha=head, verdict=verdict, reviewer_identity=reviewer)


def _built(*words: str) -> list[str]:
    argv = [*_CLEAR, *words]
    return worker_argv(argv, classify(argv))


_EDIT = ["teatree", "post", "edit"]


_POST = ["teatree", "post"]


class TestAgentSandboxOnBehalfArgv:
    def test_a_pass_recorded_at_the_commit_is_cleared_under_the_reviewer_who_recorded_it(self) -> None:
        _record("merge_safe", "cold-reviewer-2664")

        built = _built(f"--reviewed-sha={_HEAD}", "--forge", "gitlab")

        assert built == [
            *_CLEAR,
            "--forge",
            "gitlab",
            "--reviewed-sha",
            _HEAD,
            "--reviewer-identity",
            "cold-reviewer-2664",
        ]

    def test_no_recorded_verdict_is_refused_naming_the_missing_one(self) -> None:
        with pytest.raises(NotTheRunsToSetError) as refusal:
            _built("--reviewed-sha", _HEAD)

        assert str(refusal.value).startswith(_MISSING)

    def test_a_pass_recorded_at_another_commit_is_refused(self) -> None:
        _record("merge_safe", "cold-reviewer-2664", head=_OTHER_HEAD)

        with pytest.raises(NotTheRunsToSetError) as refusal:
            _built("--reviewed-sha", _HEAD)

        assert str(refusal.value).startswith(_MISSING)

    def test_a_standing_hold_at_the_commit_is_refused_even_beside_a_pass(self) -> None:
        _record("hold", "cold-reviewer-2664")
        _record("merge_safe", "cold-reviewer-other")

        with pytest.raises(NotTheRunsToSetError) as refusal:
            _built("--reviewed-sha", _HEAD)

        assert str(refusal.value).startswith(_MISSING)

    @pytest.mark.parametrize(
        ("words", "said"),
        [
            ((), "--reviewed-sha names the commit whose recorded review the worker looks up"),
            (
                ("--reviewed-sha", _HEAD, "--reviewer-identity", "cold-reviewer-9"),
                "--reviewer-identity is not the run's to set",
            ),
        ],
    )
    def test_the_run_names_the_commit_and_never_the_reviewer(self, words: tuple[str, ...], said: str) -> None:
        _record("merge_safe", "cold-reviewer-2664")

        with pytest.raises(NotTheRunsToSetError, match=said):
            _built(*words)

    def test_a_target_that_is_no_pull_request_number_is_refused(self) -> None:
        argv = ["teatree", "ticket", "clear", "main", _SLUG, "--reviewed-sha", _HEAD]

        with pytest.raises(NotTheRunsToSetError, match="'main' is not a pull request number"):
            worker_argv(argv, classify(argv))

    def test_an_edit_of_a_message_of_the_bot_is_built_from_the_locator_and_the_new_text(self) -> None:
        argv = [*_EDIT, "--channel", "C1", "--ts=1.2", "--text", "corrected"]

        assert worker_argv(argv, classify(argv)) == [*_EDIT, "--channel", "C1", "--text", "corrected", "--ts", "1.2"]

    @pytest.mark.parametrize(
        ("words", "said"),
        [
            (("--channel", "C1", "--ts", "1.2", "--emoji", "eyes"), "t3 post edit: --emoji is not the run's to set"),
            (("--channel", "C1", "--ts", "1.2", "C2"), "it takes 0 targets"),
        ],
    )
    def test_an_edit_names_only_the_options_of_an_edit(self, words: tuple[str, ...], said: str) -> None:
        argv = [*_EDIT, *words]

        with pytest.raises(NotTheRunsToSetError, match=said):
            worker_argv(argv, classify(argv))

    @pytest.mark.parametrize(
        ("verb", "named", "built"),
        [
            (
                "delete",
                ["--channel", "C1", "--ts", "1.2", "--thread-ts", "1.0"],
                ["--channel", "C1", "--thread-ts", "1.0", "--ts", "1.2"],
            ),
            (
                "edit",
                ["--channel", "C1", "--ts", "1.2", "--text", "corrected", "--thread-ts", "1.0"],
                ["--channel", "C1", "--text", "corrected", "--thread-ts", "1.0", "--ts", "1.2"],
            ),
            (
                "unreact",
                ["--channel", "C1", "--ts", "1.2", "--emoji", "eyes"],
                ["--channel", "C1", "--emoji", "eyes", "--ts", "1.2"],
            ),
        ],
    )
    def test_the_worker_builds_a_change_to_what_the_bot_put_in_slack_from_every_option_the_verb_takes(
        self, verb: str, named: list[str], built: list[str]
    ) -> None:
        argv = [*_POST, verb, *named]

        assert worker_argv(argv, classify(argv)) == [*_POST, verb, *built]

    @pytest.mark.parametrize(
        ("verb", "option"),
        [
            ("delete", "--text"),
            ("delete", "--emoji"),
            ("delete", "--dry-run"),
            ("edit", "--emoji"),
            ("edit", "--dry-run"),
            ("unreact", "--thread-ts"),
            ("unreact", "--text"),
            ("unreact", "--dry-run"),
        ],
    )
    def test_an_option_the_verb_does_not_take_is_refused_by_name(self, verb: str, option: str) -> None:
        argv = [*_POST, verb, "--channel", "C1", "--ts", "1.2", option, "x"]

        with pytest.raises(NotTheRunsToSetError, match=f"t3 post {verb}: {option} is not the run's to set"):
            worker_argv(argv, classify(argv))


_AUTHORIZE = ["teatree", "review", "authorize", f"{_SLUG}!2664"]
_LINKED = f"https://gitlab.com/{_SLUG}/-/merge_requests/2664"
_THREAD, _SAID_AT = "1700000000.000100", "1700000000.000300"


def _coordinating_run(level: AskerLevel, *, words: str = f"Yes, post it on {_LINKED}") -> Task:
    """A coordinating run answering *words*, which its asker wrote in a thread of the review channel."""
    ticket = Ticket.objects.create(issue_url="https://example.com/conversation/1")
    session = Session.objects.create(ticket=ticket, agent_id="coordinator")
    said = {"channel": "C0REVIEW", "slack_ts": _THREAD, "coalesced_ts": [_SAID_AT], "question": words}
    return Task.objects.create(
        ticket=ticket, session=session, phase="coordinating", slack_origin={**said, **asker_stamp(level, "U0ADMIN")}
    )


class TestAnAdminsCoordinatorRecordsHisConsent:
    @pytest.fixture(autouse=True)
    def _no_slack(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.agent_sandbox.admin_consent.messaging_from_overlay", lambda _overlay=None: None)

    def test_the_worker_names_the_admin_the_run_answers_as_the_approver(self) -> None:
        run = _coordinating_run(AskerLevel.ADMIN)

        assert worker_argv(_AUTHORIZE, classify(_AUTHORIZE), run_task=run.pk) == [
            *_AUTHORIZE,
            "--approver",
            "slack:U0ADMIN",
        ]

    def test_the_call_the_worker_builds_records_the_admins_consent(self) -> None:
        run = _coordinating_run(AskerLevel.ADMIN)
        built = worker_argv(_AUTHORIZE, classify(_AUTHORIZE), run_task=run.pk)

        result = CliRunner().invoke(app, built[1:])

        assert result.exit_code == 0, result.output
        recorded = OnBehalfApproval.objects.get(target=f"{_SLUG}!2664", action="post_comment")
        assert recorded.approver_id == "slack:U0ADMIN"

    def test_an_approver_named_by_the_run_is_refused(self) -> None:
        run = _coordinating_run(AskerLevel.ADMIN)

        with pytest.raises(NotTheRunsToSetError, match="--approver is not the run's to set"):
            worker_argv([*_AUTHORIZE, "--approver", "slack:U0SOMEONE"], classify(_AUTHORIZE), run_task=run.pk)

    def test_a_run_that_answers_a_colleague_records_no_consent(self) -> None:
        run = _coordinating_run(AskerLevel.COLLEAGUE)

        with pytest.raises(NotTheRunsToSetError, match="answers no admin"):
            worker_argv(_AUTHORIZE, classify(_AUTHORIZE), run_task=run.pk)

    def test_a_merge_request_his_words_do_not_link_is_refused_by_name(self) -> None:
        run = _coordinating_run(
            AskerLevel.ADMIN, words=f"Yes, post it on https://gitlab.com/{_SLUG}/-/merge_requests/2665"
        )

        with pytest.raises(NotTheRunsToSetError, match=f"{_SLUG}!2664 is no merge request the admin's own words link"):
            worker_argv(_AUTHORIZE, classify(_AUTHORIZE), run_task=run.pk)

    def test_a_merge_request_his_earlier_message_in_the_thread_links_is_his(self) -> None:
        PendingChatInjection.objects.create(
            channel="C0REVIEW", slack_ts="1700000000.000200", thread_ts=_THREAD, user_id="U0ADMIN", text=_LINKED
        )
        run = _coordinating_run(AskerLevel.ADMIN, words="Yes, post it")

        assert worker_argv(_AUTHORIZE, classify(_AUTHORIZE), run_task=run.pk)[-2:] == ["--approver", "slack:U0ADMIN"]

    def test_a_link_someone_else_wrote_in_the_thread_is_not_his(self) -> None:
        PendingChatInjection.objects.create(
            channel="C0REVIEW", slack_ts="1700000000.000200", thread_ts=_THREAD, user_id="U0COLLEAGUE", text=_LINKED
        )
        run = _coordinating_run(AskerLevel.ADMIN, words="Yes, post it")

        with pytest.raises(NotTheRunsToSetError, match="is no merge request the admin's own words link"):
            worker_argv(_AUTHORIZE, classify(_AUTHORIZE), run_task=run.pk)

    def test_a_message_he_linked_cannot_be_read_without_slack_and_records_nothing(self) -> None:
        PendingChatInjection.objects.create(
            channel="C0REVIEW",
            slack_ts="1700000000.000200",
            thread_ts=_THREAD,
            user_id="U0ADMIN",
            text="as asked in https://example.slack.com/archives/C0OTHER/p1700000000000400",
        )
        run = _coordinating_run(AskerLevel.ADMIN, words="Yes, post it")

        with pytest.raises(NotTheRunsToSetError, match="no Slack connection reads the message the admin linked"):
            worker_argv(_AUTHORIZE, classify(_AUTHORIZE), run_task=run.pk)
