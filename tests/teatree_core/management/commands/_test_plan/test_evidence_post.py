"""``pr post-test-plan``: the factory's evidence goes on its own MR and on the ticket's issue without an approval."""

from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase, override_settings

import teatree.core.management.commands.pr as pr_mod
from teatree.config import worktree_root
from teatree.core.backend_protocols import HEAD_SHA_UNREADABLE, UploadVerification
from teatree.core.cleanup.ticket_dirs import remove_finished
from teatree.core.management.commands._test_plan.state import evidence_heads, render_head_stamp
from teatree.core.models import OnBehalfApproval, PullRequest, Ticket
from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun, is_note_link
from tests._evidence_note_forge import NoteForge, note_forge
from tests._send_gate import allow_forge_repos
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture
from tests.teatree_core.management_commands._overlays import FULL_OVERLAY, SETTINGS, _patch_overlays

_REPO = "acme/factory"
_BOT = "factory-bot"
_MR_URL = f"https://gitlab.com/{_REPO}/-/merge_requests/100"
_ISSUE_URL = f"https://gitlab.com/{_REPO}/-/work_items/7"
_MODULE = "teatree.core.management.commands._test_plan"
_HEAD = "c" * 40
_OTHER_HEAD = "d" * 40


def _host(*, mr_author: str = _BOT, poster: str = _BOT, issue_author: str = _BOT) -> MagicMock:
    host = MagicMock()
    host.forge = "gitlab"
    host.get_pr_author.return_value = mr_author
    host.current_user.return_value = poster
    host.get_issue.return_value = {"author": {"username": issue_author}}
    host.list_pr_comments.return_value = []
    host.list_issue_comments.return_value = []
    host.post_pr_comment.return_value = {"id": 501}
    host.post_issue_comment.return_value = {"id": 900}
    host.fetch_live_head_sha.return_value = _HEAD
    return host


class TestEvidenceOnTheFactorysOwnMergeRequest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        allow_forge_repos(_REPO)
        self.ticket = Ticket.objects.create(issue_url=_ISSUE_URL, overlay="test")
        PullRequest.objects.create(ticket=self.ticket, url=_MR_URL, repo=_REPO, iid="100")
        seed_forbidding_posture()

    @pytest.fixture(autouse=True)
    def _ctx(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.tmp_path = tmp_path

    def _post(self, host: MagicMock, **options: str | list[str]) -> dict[str, object]:
        with (
            patch.object(pr_mod, "code_host_from_overlay", return_value=host),
            patch(f"{_MODULE}.mr_post.pr_web_url_for_repo_slug", return_value=_MR_URL),
            patch(f"{_MODULE}.evidence_post.pr_web_url_for_repo_slug", return_value=_MR_URL),
            patch(f"{_MODULE}.mr_post.declared_identities_for_url", return_value=(_BOT,)),
            patch("teatree.core.self_forge_identities.declared_identities_for_url", return_value=(_BOT,)),
        ):
            return cast(
                "dict[str, object]", call_command("pr", "post-test-plan", "100", **{"body": "proof", **options})
            )

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_only_the_posted_version_of_a_capture_can_go_with_the_last_checkout(self) -> None:
        root = worktree_root(overlay=self.ticket.overlay) / "7-evidence"
        shot = root / ".t3-cache" / "artifacts" / "run-one" / "proof.png"
        shot.parent.mkdir(parents=True)
        shot.write_bytes(b"first capture")
        host = _host()
        host.verify_upload.return_value = UploadVerification(ok=True, embed_url="/uploads/example/proof.png")

        receipt = self._post(host, files=[str(shot)])
        assert is_note_link(str(receipt["posted_url"]))
        self.ticket.refresh_from_db()
        assert self.ticket.extra.get("e2e_posted_captures")
        shot.write_bytes(b"new local capture")
        assert not remove_finished(root / "backend", overlay=self.ticket.overlay, ticket_id=self.ticket.pk)
        assert shot.read_bytes() == b"new local capture"

        self._post(host, files=[str(shot)])
        assert remove_finished(root / "backend", overlay=self.ticket.overlay, ticket_id=self.ticket.pk)
        assert not root.exists()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_updating_the_same_note_without_media_retires_its_old_upload_receipt(self) -> None:
        root = worktree_root(overlay=self.ticket.overlay) / "7-updated-note"
        shot = root / ".t3-cache" / "artifacts" / "proof.png"
        shot.parent.mkdir(parents=True)
        shot.write_bytes(b"capture from the first note")
        host = _host(issue_author="someone-else")
        host.verify_upload.return_value = UploadVerification(ok=True, embed_url="/uploads/example/proof.png")
        self._post(host, files=[str(shot)])
        previous = host.post_pr_comment.call_args.kwargs["body"]
        host.list_pr_comments.return_value = [{"id": 501, "body": previous}]
        host.update_pr_comment.return_value = {}

        self._post(host)

        host.update_pr_comment.assert_called_once()
        assert not remove_finished(root / "backend", overlay=self.ticket.overlay, ticket_id=self.ticket.pk)
        assert shot.read_bytes() == b"capture from the first note"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_run_keeps_the_omitted_file_and_releases_the_one_in_the_note(self) -> None:
        root = worktree_root(overlay=self.ticket.overlay) / "7-mixed-run"
        captures = root / ".t3-cache" / "artifacts"
        captures.mkdir(parents=True)
        for name in ("first.png", "second.png"):
            (captures / name).write_bytes(name.encode())
        omitted, posted = captures.iterdir()
        host = _host()
        host.verify_upload.return_value = UploadVerification(ok=True, embed_url="/uploads/example/shot.png")

        self._post(host, files=[str(posted)])
        assert not remove_finished(root / "backend", overlay=self.ticket.overlay, ticket_id=self.ticket.pk)
        assert omitted.read_bytes() == omitted.name.encode()
        assert not posted.exists()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_the_bot_posts_on_its_own_mr_with_no_approval_and_gets_the_note_link(self) -> None:
        result = self._post(_host())

        assert result["mr_note_url"] == f"{_MR_URL}#note_501"
        assert OnBehalfApproval.objects.count() == 0

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_the_ticket_gets_the_same_evidence_as_a_note_whose_link_is_the_posted_url(self) -> None:
        host = _host()
        result = self._post(host)

        host.post_issue_comment.assert_called_once()
        assert host.post_issue_comment.call_args.kwargs["issue_url"] == _ISSUE_URL
        assert result["posted_url"] == f"{_ISSUE_URL}#note_900"
        assert is_note_link(str(result["posted_url"]))

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_the_repository_is_the_tickets_pull_request_repository(self) -> None:
        host = _host()
        self._post(host)

        assert host.post_pr_comment.call_args.kwargs["repo"] == _REPO

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_merge_request_no_ticket_records_is_refused_until_its_repository_is_named(self) -> None:
        PullRequest.objects.all().delete()
        host = _host()
        result = self._post(host)

        assert "--repo" in str(result["error"])
        host.post_pr_comment.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_colleagues_mr_is_still_refused_without_an_approval(self) -> None:
        host = _host(mr_author="colleague")
        result = self._post(host)

        assert "approve-on-behalf" in str(result["error"])
        host.post_pr_comment.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_post_made_in_another_identity_than_the_authoring_bot_is_still_refused(self) -> None:
        host = _host(poster="owner")
        result = self._post(host)

        assert "approve-on-behalf" in str(result["error"])
        host.post_pr_comment.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_an_unreadable_author_keeps_the_approval_in_force(self) -> None:
        host = _host()
        host.get_pr_author.side_effect = RuntimeError("forge down")
        result = self._post(host)

        assert "approve-on-behalf" in str(result["error"])
        host.post_pr_comment.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_an_issue_a_colleague_wrote_gets_no_note_and_the_mr_note_is_the_posted_url(self) -> None:
        host = _host(issue_author="colleague")
        result = self._post(host)

        host.post_issue_comment.assert_not_called()
        assert result["issue_note_url"] == ""
        assert result["posted_url"] == f"{_MR_URL}#note_501"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_the_posted_url_it_returns_makes_a_green_run_count_as_evidence(self) -> None:
        result = self._post(_host())
        sha = "a" * 40
        E2eMandatoryRun.record(
            ticket=self.ticket, head_sha=sha, spec="e2e/x.spec.ts", result="green", posted_url=str(result["posted_url"])
        )

        assert E2eMandatoryRun.has_green_evidence(self.ticket, sha) is True

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_both_notes_name_the_merge_requests_head_as_the_forge_reports_it(self) -> None:
        host = _host()
        result = self._post(host)

        host.fetch_live_head_sha.assert_called_once_with(slug=_REPO, pr_id=100)
        assert evidence_heads(host.post_pr_comment.call_args.kwargs["body"]) == {_HEAD}
        assert evidence_heads(host.post_issue_comment.call_args.kwargs["body"]) == {_HEAD}
        assert result["head_sha"] == _HEAD

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_plan_that_names_a_head_itself_is_refused(self) -> None:
        stamp = render_head_stamp(head_sha=_OTHER_HEAD)
        for field in ("body", "title"):
            with self.subTest(field=field):
                host = _host()
                result = self._post(host, **{field: f"proof {stamp}"})

                assert "names a head itself" in str(result["error"])
                host.post_pr_comment.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_head_that_cannot_be_read_posts_a_note_that_names_no_commit(self) -> None:
        for unreadable in (HEAD_SHA_UNREADABLE, "", "abc123"):
            with self.subTest(head=unreadable):
                host = _host()
                host.fetch_live_head_sha.return_value = unreadable
                result = self._post(host)

                assert evidence_heads(host.post_pr_comment.call_args.kwargs["body"]) == set()
                assert result["head_sha"] == ""

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_run_is_recorded_against_the_note_it_posted_and_only_at_that_head(self) -> None:
        host = _host()
        result = self._post(host)
        posted = {"id": 900, "author": {"username": _BOT}, "body": host.post_issue_comment.call_args.kwargs["body"]}

        def record(head_sha: str) -> None:
            with note_forge(NoteForge(issue_notes=[posted], user=_BOT)):
                call_command(
                    "lifecycle",
                    "record-e2e-run",
                    str(self.ticket.pk),
                    "--spec",
                    "e2e/x.spec.ts",
                    "--head-sha",
                    head_sha,
                    "--posted-url",
                    str(result["posted_url"]),
                )

        with pytest.raises(SystemExit):
            record(_OTHER_HEAD)
        record(_HEAD)

        assert E2eMandatoryRun.has_green_evidence(self.ticket, _OTHER_HEAD) is False
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _HEAD) is True
