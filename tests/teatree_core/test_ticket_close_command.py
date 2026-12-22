"""`t3 ticket close` — close an issue we filed through the one facade, with its reason in the description.

The verb is a thin wrapper over `close_with_rationale`; its delivery and hold rules have their own tests in
`test_issue_hygiene`. These pin what the wrapper adds: routing, the refusal exits, and that no comment is posted.
"""

import io
import json
import tempfile
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.backends import loader as loader_mod
from teatree.core import overlay_loader as overlay_loader_mod
from teatree.core.backend_protocols import IssueCloseReason
from teatree.core.modelkit.phases import BACKLOG_SWEEP_PHASE
from teatree.core.models import ConfigSetting, TicketSweepRun
from teatree.utils.env import RUN_TASK_ENV, scoped_environ
from tests._declared_repos import STANDARD_ACTIONS, declaring, entry
from tests.factories import TaskFactory
from tests.teatree_core.conftest import CommandOverlay

_MOCK_OVERLAY = {"test": CommandOverlay()}
_ISSUE_URL = "https://gitlab.com/org/repo/-/work_items/573"
_OWNER = "alice.example"


@pytest.fixture(autouse=True)
def _allow_expected_issue_repo() -> None:
    ConfigSetting.objects.set_value("send_proxy_allowlist", ["gitlab:org/repo"])


def _host(*, author: str = _OWNER) -> MagicMock:
    host = MagicMock()
    host.get_issue.return_value = {
        "web_url": _ISSUE_URL,
        "description": "Original body.",
        "author": {"username": author},
        "updated_at": "2026-09-22T00:00:00Z",
    }
    host.current_user.return_value = _OWNER
    host.repo_for_issue_url.return_value = "org/repo"

    def _update(*, issue_url: str, body: str) -> dict[str, object]:
        host.get_issue.return_value = {**host.get_issue.return_value, "description": body}
        return {"web_url": issue_url}

    host.update_issue.side_effect = _update
    host.close_issue.return_value = {"state": "closed", "state_reason": "not_planned"}
    return host


def _run(host: MagicMock | None, **kwargs: object) -> dict[str, object]:
    with (
        patch.object(overlay_loader_mod, "get_all_overlays", return_value=_MOCK_OVERLAY),
        patch.object(loader_mod, "get_code_host_for_url", return_value=host),
    ):
        return cast("dict[str, object]", call_command("ticket", "close", _ISSUE_URL, **kwargs))


def _refused(host: MagicMock | None, **kwargs: object) -> str:
    err = io.StringIO()
    with (
        patch.object(overlay_loader_mod, "get_all_overlays", return_value=_MOCK_OVERLAY),
        patch.object(loader_mod, "get_code_host_for_url", return_value=host),
        pytest.raises(SystemExit) as caught,
    ):
        call_command("ticket", "close", _ISSUE_URL, stderr=err, **kwargs)
    assert caught.value.code == 1
    return err.getvalue()


class TicketCloseTest(TestCase):
    def test_a_not_planned_close_records_the_reason_in_the_description_and_posts_no_comment(self) -> None:
        host = _host()
        with tempfile.TemporaryDirectory() as tmp:
            body_path = Path(tmp) / "why.md"
            body_path.write_text("Landed through another change on main.", encoding="utf-8")

            result = _run(host, reason="not_planned", body_file=str(body_path))

        assert result == {"issue_url": _ISSUE_URL, "outcome": "closed", "reason": "not_planned"}
        written = host.update_issue.call_args.kwargs["body"]
        assert written.startswith("Original body.")
        assert "Closed" in written
        assert "Landed through another change on main." in written
        host.close_issue.assert_called_once_with(issue_url=_ISSUE_URL, reason=IssueCloseReason.NOT_PLANNED)
        host.post_issue_comment.assert_not_called()

    def test_an_issue_someone_else_filed_is_refused_as_external_and_nothing_is_written(self) -> None:
        host = _host(author="someone.else")

        refusal = _refused(host, reason="not_planned", body="No longer wanted.")

        assert "external_refused" in refusal
        host.update_issue.assert_not_called()
        host.close_issue.assert_not_called()
        host.post_issue_comment.assert_not_called()

    def test_a_completed_close_with_no_delivery_is_refused_and_nothing_is_written(self) -> None:
        host = _host()

        refusal = _refused(host, reason="completed", body="Done.")

        assert "cannot be closed as completed" in refusal
        host.update_issue.assert_not_called()
        host.close_issue.assert_not_called()

    def test_a_missing_reason_an_unknown_reason_and_an_empty_body_are_each_refused(self) -> None:
        for kwargs, expected in (
            ({"body": "why"}, "--reason"),
            ({"reason": "wontfix", "body": "why"}, "--reason"),
            ({"reason": "not_planned"}, "--body"),
        ):
            with self.subTest(kwargs=kwargs):
                host = _host()

                assert expected in _refused(host, **kwargs)
                host.close_issue.assert_not_called()

    def test_an_issue_no_overlay_host_serves_is_refused(self) -> None:
        assert "No code host could be resolved" in _refused(None, reason="not_planned", body="why")

    def test_a_backlog_sweep_task_closes_no_product_issue_though_it_names_no_sweep_run(self) -> None:
        host = _host()
        with (
            declaring([entry("factory", "org/factory"), entry("product", "org/repo")], factory_repo="factory"),
            scoped_environ({RUN_TASK_ENV: str(TaskFactory(phase=BACKLOG_SWEEP_PHASE).pk)}),
        ):
            refusal = _refused(host, reason="not_planned", body="Folded into the host.")

        assert "a loop sweep writes only in repositories with sweep_issues" in refusal
        host.update_issue.assert_not_called()
        host.close_issue.assert_not_called()

    def test_a_backlog_sweep_task_closes_a_factory_issue_only_under_its_own_run(self) -> None:
        with (
            declaring(
                [entry("factory", "org/repo", actions=[*STANDARD_ACTIONS, "sweep_issues"])], factory_repo="factory"
            ),
            scoped_environ({RUN_TASK_ENV: str(TaskFactory(phase=BACKLOG_SWEEP_PHASE).pk)}),
        ):
            host = _host()
            assert "under the open run its task began" in _refused(host, reason="not_planned", body="Folded.")
            host.close_issue.assert_not_called()
            begun = io.StringIO()
            call_command("ticket", "sweep-begin", "--json", stdout=begun)
            run_id = json.loads(begun.getvalue())["run_id"]
            _run(_host(), reason="not_planned", body="Folded.", sweep_run_id=run_id)

        assert TicketSweepRun.objects.get(run_id=run_id).changed_urls == [_ISSUE_URL]
