"""``pr ensure-remote-pr``: the MR for a branch that exists on the forge only."""

import io
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.forge_pr_probe import read_open_pr_url
from teatree.core.management.commands import _ensure_pr, _ensure_pr_remote
from teatree.core.management.commands._ensure_pr_result import PR_UNKNOWN_DEFERRAL
from teatree.core.modelkit import gate_registry
from teatree.core.models.known_issue import KnownIssue
from teatree.core.send_proxy import OutboundBlockedError
from teatree.types import ValidationResult
from tests.teatree_core.pr_command._shared import _MOCK_OVERLAY

_SLUG = "example-org/infra/charts"
_REMOTE = f"https://gitlab.com/{_SLUG}.git"
_BRANCH = "fix/cron-scheduling"
_TITLE = "fix(cron): schedule on a free node"
_BODY = f"{_TITLE}\n\n## What\nMoves the job.\n\n## Why\nIt was starved."
_MR_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/7"
_WAITING = "1 approval from group example-org; its author cannot give it"


def _forge(*, open_url: str | None = "", unshipped: tuple[str, ...] = (_BRANCH,)) -> MagicMock:
    host = MagicMock()
    host.current_user.return_value = "tester"
    host.fetch_open_pr_url_for_branch.return_value = open_url
    host.list_unshipped_branches.return_value = list(unshipped)
    host.create_pr.return_value = {"web_url": _MR_URL}
    host.is_assignable.return_value = False
    host.get_mr_approvals.return_value = {
        "approvals_left": 1,
        "approved_by": [],
        "unresolved_resolvable": 0,
        "eligible_approvers": ["group example-org"],
    }
    host.fetch_pr_author.return_value = "tester"
    return host


@contextmanager
def _forge_only(host: MagicMock | None, *, errors: tuple[str, ...] = ()) -> Generator[MagicMock]:
    provider = MagicMock()
    provider.get_code_host_for_url.return_value = host
    verdict = ValidationResult(errors=list(errors), warnings=[])
    with (
        patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
        patch.object(_ensure_pr_remote, "get_backend_provider", return_value=provider),
        patch.object(_ensure_pr_remote, "unreachable_control_db_reason", return_value=None),
        patch.object(_MOCK_OVERLAY["test"], "validate_pr", return_value=verdict) as validate_pr,
        patch.object(_ensure_pr, "verify_pr_exists", return_value=MagicMock(confirmed=True)),
    ):
        yield validate_pr


def _ensure_pr_cli(*args: str, stdin: str = _BODY) -> dict[str, object]:
    with patch("sys.stdin", io.StringIO(stdin)):
        return cast("dict[str, object]", call_command("pr", "ensure-remote-pr", "--branch", _BRANCH, *args))


class TestForgeOnlyBranchGetsItsMr(TestCase):
    def test_the_mr_is_opened_from_the_forge_with_the_callers_text(self) -> None:
        host = _forge()
        with _forge_only(host) as validate_pr:
            result = _ensure_pr_cli("--project", _SLUG, "--title", _TITLE, "--description-file", "-", "--draft")

        assert result == {"branch": _BRANCH, "url": _MR_URL, "waiting_for": _WAITING}
        spec = host.create_pr.call_args.args[0]
        assert (spec.repo, spec.branch, spec.title, spec.draft) == (_SLUG, _BRANCH, _TITLE, True)
        assert spec.description.startswith(_BODY)
        validate_pr.assert_called_once_with(_TITLE, spec.description, repo=_SLUG)

    def test_a_project_url_is_accepted_and_no_description_gets_a_generated_body(self) -> None:
        host = _forge()
        with _forge_only(host):
            result = _ensure_pr_cli("--project", _REMOTE, "--title", _TITLE)

        assert result["url"] == _MR_URL
        spec = host.create_pr.call_args.args[0]
        assert spec.repo == _SLUG
        assert spec.description.startswith(_TITLE)
        assert "## What" in spec.description
        assert spec.draft is False

    def test_the_host_is_built_for_the_project_remote_so_the_declared_author_applies(self) -> None:
        host = _forge()
        with _forge_only(host), patch.object(_ensure_pr_remote, "get_backend_provider") as get_provider:
            get_provider.return_value.get_code_host_for_url.return_value = host
            _ensure_pr_cli("--project", _SLUG, "--title", _TITLE, "--description-file", "-")

        assert get_provider.return_value.get_code_host_for_url.call_args.args[1] == _REMOTE

    def test_an_open_mr_is_returned_not_duplicated(self) -> None:
        host = _forge(open_url=_MR_URL)
        with _forge_only(host):
            result = _ensure_pr_cli("--project", _SLUG, "--title", _TITLE, "--description-file", "-")

        assert result == {"skipped": "open PR exists", "branch": _BRANCH, "url": _MR_URL, "waiting_for": _WAITING}
        host.create_pr.assert_not_called()


class TestAWithheldCreateIsAnErrorResult(TestCase):
    def test_a_refusal_of_the_create_is_returned_as_the_error_and_never_raised(self) -> None:
        host = _forge()
        host.create_pr.side_effect = OutboundBlockedError("capability_missing: mr_write on example-org/infra/charts: x")
        with _forge_only(host):
            result = _ensure_pr_cli("--project", _SLUG, "--title", _TITLE, "--description-file", "-")

        assert result == {"branch": _BRANCH, "error": "capability_missing: mr_write on example-org/infra/charts: x"}


class TestForgeOnlyRouteRefusesWithoutCreating(TestCase):
    def test_a_forge_read_cannot_clear_an_authoring_refusal(self) -> None:
        args = ("--project", _SLUG, "--title", _TITLE)
        refused = self._refused(None, *args)
        assert "no code host credential" in str(refused["error"])
        notice = KnownIssue.objects.open().get()
        assert "Effect:" in notice.summary
        assert "Fix:" in notice.summary

        assert read_open_pr_url(_forge(open_url=_MR_URL), repo=_SLUG, branch=_BRANCH, remote=_REMOTE) == _MR_URL
        notice.refresh_from_db()
        assert notice.resolved_at is None

        refused = self._refused(_forge(open_url=None), *args)
        assert refused["error"] == PR_UNKNOWN_DEFERRAL
        notice.refresh_from_db()
        assert notice.resolved_at is not None
        assert KnownIssue.objects.open().get().fingerprint == f"forge_pr_unreadable:gitlab.com/{_SLUG}"

    def _refused(
        self, host: MagicMock | None, *args: str, errors: tuple[str, ...] = (), stdin: str = _BODY
    ) -> dict[str, object]:
        with _forge_only(host, errors=errors):
            result = _ensure_pr_cli(*args, stdin=stdin)
        if host is not None:
            host.create_pr.assert_not_called()
        return result

    def test_a_title_the_validator_rejects_is_refused(self) -> None:
        result = self._refused(
            _forge(), "--project", _SLUG, "--title", "nope", "--description-file", "-", errors=("bad title",)
        )
        assert "bad title" in str(result["error"])

    def test_a_body_that_defers_work_without_an_open_obligation_is_refused_and_one_that_cites_it_opens(self) -> None:
        deferring = f"{_BODY}\n\nThe retry budget is a follow-up."
        with patch.dict(gate_registry._REGISTRY):
            gate_registry.register_resolver(gate_registry.OPEN_OBLIGATION, lambda pk: pk == 12)
            refused = self._refused(
                _forge(), "--project", _SLUG, "--title", _TITLE, "--description-file", "-", stdin=deferring
            )
            host = _forge()
            with _forge_only(host):
                carried = _ensure_pr_cli(
                    "--project",
                    _SLUG,
                    "--title",
                    _TITLE,
                    "--description-file",
                    "-",
                    stdin=f"{deferring} (obligation:12)",
                )

        assert "follow-up" in str(refused["error"])
        assert carried["url"] == _MR_URL

    def test_an_unreadable_open_mr_state_is_never_read_as_absence(self) -> None:
        result = self._refused(_forge(open_url=None), "--project", _SLUG, "--title", _TITLE, "--description-file", "-")
        assert result["error"] == PR_UNKNOWN_DEFERRAL

    def test_forge_read_notice_closes_when_the_same_repository_answers(self) -> None:
        args = ("--project", _SLUG, "--title", _TITLE, "--description-file", "-")
        self._refused(_forge(open_url=None), *args)
        self._refused(_forge(open_url=None), *args)

        [issue] = KnownIssue.objects.open()
        assert _SLUG in issue.summary
        assert "Effect:" in issue.summary
        assert "Fix:" in issue.summary

        malformed = self._refused(_forge(open_url=" \t"), *args)
        assert malformed.get("error") == PR_UNKNOWN_DEFERRAL
        assert KnownIssue.objects.open().get().pk == issue.pk

        with _forge_only(_forge(open_url=_MR_URL)):
            assert _ensure_pr_cli(*args)["url"] == _MR_URL
        assert not KnownIssue.objects.open().exists()

    def test_a_branch_the_forge_does_not_hold_is_skipped(self) -> None:
        result = self._refused(_forge(unshipped=()), "--project", _SLUG, "--title", _TITLE, "--description-file", "-")
        assert _BRANCH in str(result["skipped"])
        assert _SLUG in str(result["skipped"])

    def test_no_credential_for_the_project_is_named(self) -> None:
        result = self._refused(None, "--project", _SLUG, "--title", _TITLE, "--description-file", "-")
        assert _REMOTE in str(result["error"])

    def test_a_missing_title_is_refused_because_no_commit_is_readable(self) -> None:
        result = self._refused(_forge(), "--project", _SLUG, "--description-file", "-")
        assert "--title" in str(result["error"])

    def test_a_missing_project_is_refused(self) -> None:
        result = self._refused(_forge(), "--title", _TITLE)
        assert "--project" in str(result["error"])

    def test_an_unapprovable_author_is_refused_before_the_create(self) -> None:
        host = _forge()
        with patch.object(_ensure_pr_remote, "unapprovable_author_refusal", return_value="the author cannot approve"):
            result = self._refused(host, "--project", _SLUG, "--title", _TITLE, "--description-file", "-")
        assert result["error"] == "the author cannot approve"


class TestTheDescriptionComesFromStdinOnly(TestCase):
    def test_a_path_is_refused_before_it_is_read_or_the_forge_is_asked(self) -> None:
        host = _forge()
        with tempfile.TemporaryDirectory() as folder:
            worker_file = Path(folder) / "worker-side.md"
            worker_file.write_text("worker-side text", encoding="utf-8")
            for named in (str(worker_file), "/dev/stdin"):
                with (
                    _forge_only(host),
                    patch.object(_ensure_pr_remote, "get_backend_provider") as get_provider,
                    patch.object(_ensure_pr_remote, "unreachable_control_db_reason") as control_db,
                ):
                    result = _ensure_pr_cli("--project", _SLUG, "--title", _TITLE, "--description-file", named)

                assert "'-'" in str(result["error"]), named
                get_provider.assert_not_called()
                control_db.assert_not_called()
        host.create_pr.assert_not_called()

    def test_a_dash_reads_the_description_from_stdin(self) -> None:
        host = _forge()
        with _forge_only(host):
            _ensure_pr_cli("--project", _SLUG, "--title", _TITLE, "--description-file", "-", stdin=_BODY)

        assert host.create_pr.call_args.args[0].description.startswith(_BODY)
