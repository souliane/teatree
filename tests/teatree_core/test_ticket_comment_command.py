"""`t3 ticket comment` — record a note on an issue where its `--purpose` belongs.

The command used to post whatever it was given as a comment. A lane reads the
description and never the comments, so that silently dropped every requirement
it carried. These tests pin the routing (normative → description, observational
→ comment), the refusals (no purpose, external author), and the pre-existing
behaviour the rewrite had to keep: `--body-file`, the empty-body guard, the
no-host guard, and forge-error propagation.
"""

import io
import json
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.backends import loader as loader_mod
from teatree.core import overlay_loader as overlay_loader_mod
from teatree.core.modelkit.phases import BACKLOG_SWEEP_PHASE
from teatree.core.models import ConfigSetting, OwnerGrant, OwnerGrantUse, PullRequest, Ticket, TicketSweepRun
from teatree.core.models.owner_grant import ALL_GATES, GrantScope, GrantWitness
from teatree.utils.env import RUN_TASK_ENV, scoped_environ
from tests._declared_repos import STANDARD_ACTIONS, declaring, entry
from tests.factories import TaskFactory
from tests.teatree_core.conftest import CommandOverlay

_MOCK_OVERLAY = {"test": CommandOverlay()}
_ISSUE_URL = "https://gitlab.com/org/repo/-/work_items/469"
_OWNER = "alice.example"


@pytest.fixture(autouse=True)
def _allow_expected_issue_repo() -> None:
    ConfigSetting.objects.set_value("send_proxy_allowlist", ["gitlab:org/repo"])


def _owner_host(*, author: str = _OWNER, description: str = "Original body.") -> MagicMock:
    host = MagicMock()
    host.get_issue.return_value = {
        "web_url": _ISSUE_URL,
        "description": description,
        "author": {"username": author},
        "updated_at": "2026-09-22T00:00:00Z",
    }
    host.current_user.return_value = _OWNER
    host.repo_for_issue_url.return_value = "org/repo"
    host.post_issue_comment.return_value = {"id": 4242}

    def _update(*, issue_url: str, body: str) -> dict[str, object]:
        host.get_issue.return_value = {**host.get_issue.return_value, "description": body}
        return {"web_url": issue_url}

    host.update_issue.side_effect = _update
    return host


def _run(host: MagicMock | None, **kwargs: object) -> dict[str, object]:
    with (
        patch.object(overlay_loader_mod, "get_all_overlays", return_value=_MOCK_OVERLAY),
        patch.object(loader_mod, "get_code_host_for_url", return_value=host),
    ):
        return cast("dict[str, object]", call_command("ticket", "comment", _ISSUE_URL, **kwargs))


def _refused(host: MagicMock | None, **kwargs: object) -> str:
    err = io.StringIO()
    with (
        patch.object(overlay_loader_mod, "get_all_overlays", return_value=_MOCK_OVERLAY),
        patch.object(loader_mod, "get_code_host_for_url", return_value=host),
        pytest.raises(SystemExit) as caught,
    ):
        call_command("ticket", "comment", _ISSUE_URL, stderr=err, **kwargs)
    assert caught.value.code == 1
    return err.getvalue()


class TicketCommentPurposeRoutingTest(TestCase):
    def test_a_requirement_appends_to_the_description_and_posts_no_comment(self) -> None:
        host = _owner_host()
        result = _run(host, purpose="requirement", body="also handle the empty case")

        assert result["outcome"] == "appended"
        assert result["purpose"] == "requirement"
        host.post_issue_comment.assert_not_called()
        written = host.update_issue.call_args.kwargs["body"]
        assert written.startswith("Original body.")
        assert "also handle the empty case" in written

    def test_a_status_note_still_posts_a_comment(self) -> None:
        host = _owner_host()
        result = _run(host, purpose="status", body="A clarifying question")

        assert result == {
            "issue_url": _ISSUE_URL,
            "outcome": "commented",
            "purpose": "status",
            "comment_id": 4242,
        }
        host.post_issue_comment.assert_called_once_with(issue_url=_ISSUE_URL, body="A clarifying question")
        host.update_issue.assert_not_called()

    def test_a_sweep_run_refuses_even_an_observational_comment(self) -> None:
        host = _owner_host()
        refusal = _refused(host, purpose="evidence", body="a screenshot", sweep_run_id="run-1")

        assert "sweep posts no comments" in refusal
        host.post_issue_comment.assert_not_called()

    def test_an_externally_authored_ticket_is_refused_entirely(self) -> None:
        host = _owner_host(author="someone.else")
        refusal = _refused(host, purpose="requirement", body="do X")

        assert "refusing to modify" in refusal
        host.update_issue.assert_not_called()
        host.post_issue_comment.assert_not_called()


class TicketCommentOurTicketsOnlyTest(TestCase):
    def test_a_status_comment_on_a_colleagues_ticket_is_refused(self) -> None:
        host = _owner_host(author="someone.else")
        refusal = _refused(host, purpose="status", body="a note")

        assert "refusing to modify" in refusal
        host.post_issue_comment.assert_not_called()


_SCOPE_REFUSAL = "a loop sweep writes only in repositories with sweep_issues"
_FACTORY_AND_PRODUCT = [entry("factory", "org/factory"), entry("product", "org/repo")]


@contextmanager
def _a_run_of(phase: str) -> Generator[None]:
    with scoped_environ({RUN_TASK_ENV: str(TaskFactory(phase=phase).pk)}):
        yield


def _begun_run() -> str:
    begun = io.StringIO()
    call_command("ticket", "sweep-begin", "--json", stdout=begun)
    return cast("str", json.loads(begun.getvalue())["run_id"])


class TicketCommentLoopSweepScopeTest(TestCase):
    def test_a_backlog_sweep_task_is_refused_an_owner_filed_product_issue_before_reading_it(self) -> None:
        host = _owner_host()
        with declaring(_FACTORY_AND_PRODUCT, factory_repo="factory"), _a_run_of(BACKLOG_SWEEP_PHASE):
            refusal = _refused(host, purpose="decision", body="folded")

        assert _SCOPE_REFUSAL in refusal
        assert "authored by" not in refusal
        host.get_issue.assert_not_called()
        host.update_issue.assert_not_called()

    def test_a_backlog_sweep_task_writes_on_the_factory_repositorys_issue_under_its_own_run_only(self) -> None:
        with _a_run_of(BACKLOG_SWEEP_PHASE):
            earlier = _begun_run()
        with (
            declaring(
                [entry("factory", "org/repo", actions=[*STANDARD_ACTIONS, "sweep_issues"])], factory_repo="factory"
            ),
            _a_run_of(BACKLOG_SWEEP_PHASE),
        ):
            own = _begun_run()
            for carried in ("", earlier):
                host = _owner_host()
                assert "under the open run its task began" in _refused(
                    host, purpose="decision", body="folded", sweep_run_id=carried
                )
                host.update_issue.assert_not_called()
            result = _run(_owner_host(), purpose="decision", body="folded", sweep_run_id=own)

        assert result["outcome"] == "appended"
        assert TicketSweepRun.objects.get(run_id=own).changed_urls == [_ISSUE_URL]

    def test_a_run_task_the_worker_named_that_does_not_exist_writes_nothing(self) -> None:
        host = _owner_host()
        with scoped_environ({RUN_TASK_ENV: "999999"}):
            refusal = _refused(host, purpose="decision", body="folded")

        assert f"{RUN_TASK_ENV}=999999 names no run task" in refusal
        host.update_issue.assert_not_called()

    def test_a_closed_factory_repository_is_out_of_the_scope(self) -> None:
        host = _owner_host()
        closed = entry("factory", "org/repo", closed=True)
        with declaring([closed], factory_repo="factory"), _a_run_of(BACKLOG_SWEEP_PHASE):
            assert _SCOPE_REFUSAL in _refused(host, purpose="decision", body="folded")

    def test_an_unreadable_declaration_refuses_every_backlog_sweep_write(self) -> None:
        host = _owner_host()
        with (
            declaring(
                [entry("factory", "org/repo", actions=[*STANDARD_ACTIONS, "sweep_issues"])],
                factory_repo="factory",
                readable=False,
            ),
            _a_run_of(BACKLOG_SWEEP_PHASE),
        ):
            refusal = _refused(host, purpose="decision", body="folded")

        assert _SCOPE_REFUSAL in refusal
        host.update_issue.assert_not_called()

    def test_a_backlog_sweep_task_posts_no_comment_though_it_names_no_sweep_run(self) -> None:
        host = _owner_host()
        with (
            declaring(
                [entry("factory", "org/repo", actions=[*STANDARD_ACTIONS, "sweep_issues"])], factory_repo="factory"
            ),
            _a_run_of(BACKLOG_SWEEP_PHASE),
        ):
            refusal = _refused(host, purpose="status", body="a note")

        assert "a sweep posts no comments" in refusal
        host.post_issue_comment.assert_not_called()

    def test_a_loop_runs_id_holds_its_write_to_the_scope_outside_the_task(self) -> None:
        host = _owner_host()
        run_id = TicketSweepRun.objects.begin(source="loop").run_id
        with declaring(_FACTORY_AND_PRODUCT, factory_repo="factory"):
            assert _SCOPE_REFUSAL in _refused(host, purpose="decision", body="folded", sweep_run_id=run_id)

    def test_another_task_and_the_owners_own_sweep_still_write_on_a_product_issue(self) -> None:
        interactive = TicketSweepRun.objects.begin(source="interactive").run_id
        for context in (_a_run_of("coding"), nullcontext()):
            host = _owner_host()
            with declaring(_FACTORY_AND_PRODUCT, factory_repo="factory"), context:
                result = _run(host, purpose="decision", body="folded", sweep_run_id=interactive)

            assert result["outcome"] == "appended"


_NOTE_GATE = ("raw_issue_write",)


def _grant(subject: str, *, gates: tuple[str, ...] = _NOTE_GATE, found: bool = True) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote="post the hand-over on that ticket",
        source="slack:C1/1700000000.000100",
        recorded_by="slack-listener:U1",
        scope=GrantScope(gates=gates, subject=subject),
        witness=GrantWitness(quote_found=found),
    )


class TicketCommentOnAnotherBotsTicketUnderAGrantTest(TestCase):
    def test_a_status_note_posts_under_a_grant_naming_the_gate_and_the_issue_and_records_its_use(self) -> None:
        for subject in (_ISSUE_URL, _ISSUE_URL.replace("/-/work_items/", "/-/issues/")):
            with self.subTest(subject=subject):
                host = _owner_host(author="another.bot")
                grant = _grant(subject)

                result = _run(host, purpose="status", body="where the next engineer picks up")

                assert result["outcome"] == "commented"
                host.post_issue_comment.assert_called_once_with(
                    issue_url=_ISSUE_URL, body="where the next engineer picks up"
                )
                use = OwnerGrantUse.objects.get(grant=grant)
                assert (use.gate, use.subject, use.verified) == ("raw_issue_write", _ISSUE_URL, True)

    def test_a_grant_on_a_linked_merge_request_or_for_every_gate_does_not_cover_the_note(self) -> None:
        host = _owner_host(author="another.bot")
        ticket = Ticket.objects.create(issue_url=_ISSUE_URL, overlay="test")
        linked = "https://gitlab.com/org/repo/-/merge_requests/12"
        PullRequest.objects.create(ticket=ticket, url=linked, repo="org/repo", iid="12")
        _grant(linked)
        _grant(_ISSUE_URL, gates=(ALL_GATES,))

        assert "refusing to modify" in _refused(host, purpose="status", body="a note")
        host.post_issue_comment.assert_not_called()
        assert not OwnerGrantUse.objects.exists()

    def test_without_a_covering_grant_the_note_is_refused_and_names_the_grant_route(self) -> None:
        host = _owner_host(author="another.bot")
        _grant("https://gitlab.com/org/repo/-/work_items/470")
        _grant(_ISSUE_URL, found=False)
        _grant(_ISSUE_URL, gates=("held_file",))

        refusal = _refused(host, purpose="status", body="a note")

        assert "refusing to modify" in refusal
        assert "owner grant naming the raw_issue_write gate" in refusal
        assert f"--subject-url {_ISSUE_URL}" in refusal
        host.post_issue_comment.assert_not_called()
        assert not OwnerGrantUse.objects.exists()

    def test_a_grant_never_lets_a_note_rewrite_another_bots_description(self) -> None:
        host = _owner_host(author="another.bot")
        _grant(_ISSUE_URL)

        assert "refusing to modify" in _refused(host, purpose="requirement", body="do X")
        host.update_issue.assert_not_called()
        assert not OwnerGrantUse.objects.exists()


class TicketCommentRefusalTest(TestCase):
    def test_an_untyped_note_is_refused_and_names_the_purposes(self) -> None:
        host = _owner_host()
        refusal = _refused(host, body="something")

        assert "explicit purpose" in refusal
        assert "requirement" in refusal
        host.post_issue_comment.assert_not_called()
        host.update_issue.assert_not_called()

    def test_an_unknown_purpose_is_refused(self) -> None:
        host = _owner_host()
        refusal = _refused(host, purpose="urgent", body="something")

        assert "explicit purpose" in refusal
        host.post_issue_comment.assert_not_called()


class TicketCommentBodyFileTest(TestCase):
    def test_reads_body_from_file(self) -> None:
        import tempfile
        from pathlib import Path

        host = _owner_host()
        with tempfile.TemporaryDirectory() as tmp:
            body_path = Path(tmp) / "comment.md"
            body_path.write_text("From a file\n", encoding="utf-8")
            _run(host, purpose="status", body_file=str(body_path))

        host.post_issue_comment.assert_called_once_with(issue_url=_ISSUE_URL, body="From a file\n")


class TicketCommentErrorTest(TestCase):
    def test_errors_when_no_body_supplied(self) -> None:
        assert "No note body: pass --body or --body-file" in _refused(_owner_host(), purpose="status")

    def test_errors_when_no_code_host_resolves(self) -> None:
        assert f"No code host could be resolved for {_ISSUE_URL}" in _refused(None, purpose="status", body="hi")

    def test_propagates_code_host_error(self) -> None:
        host = _owner_host()
        host.post_issue_comment.return_value = {"error": "Could not resolve project: org/repo"}
        assert "Could not resolve project: org/repo" in _refused(host, purpose="status", body="hi")

    def test_a_failed_description_update_is_reported_not_swallowed(self) -> None:
        host = _owner_host()
        host.update_issue.side_effect = None
        host.update_issue.return_value = {"error": "Could not resolve project: org/repo"}
        assert "Could not resolve project: org/repo" in _refused(host, purpose="requirement", body="do X")
