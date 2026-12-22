"""One-off cleanup of foreign-authored review-request nag rows."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command, get_commands
from django.core.management.base import CommandError
from django.utils import timezone

from teatree.core.models import ReviewRequestPost

pytestmark = pytest.mark.django_db

_COMMAND = "teatree.ops.management.commands.retire_foreign_review_requests"


def _post(index: int, *, done: bool = False) -> ReviewRequestPost:
    return ReviewRequestPost.objects.create(
        mr_url=f"https://gitlab.example/team/repo/-/merge_requests/{index}",
        slack_channel_id="C_REVIEW",
        slack_thread_ts=f"1.{index}",
        done_at=timezone.now() if done else None,
    )


def _manifest(path: Path, *rows: ReviewRequestPost) -> Path:
    path.write_text(json.dumps({"row_ids": [row.pk for row in rows]}), encoding="utf-8")
    return path


class TestRetireForeignReviewRequests:
    def test_command_is_registered(self) -> None:
        assert "retire_foreign_review_requests" in get_commands()

    def test_dry_run_is_default_and_mutates_nothing(self, tmp_path: Path) -> None:
        row = _post(1)
        manifest = _manifest(tmp_path / "manifest.json", row)
        with patch(f"{_COMMAND}._owner_authorship", return_value=False):
            call_command("retire_foreign_review_requests", "--manifest", str(manifest))

        row.refresh_from_db()
        assert row.done_at is None

    def test_apply_updates_exact_manifest_and_exports_originals(self, tmp_path: Path) -> None:
        foreign = _post(2)
        untouched = _post(3)
        manifest = _manifest(tmp_path / "manifest.json", foreign)
        export = tmp_path / "originals.json"
        with patch(f"{_COMMAND}._owner_authorship", return_value=False):
            call_command(
                "retire_foreign_review_requests",
                "--manifest",
                str(manifest),
                "--export",
                str(export),
                "--apply",
            )

        foreign.refresh_from_db()
        untouched.refresh_from_db()
        assert foreign.done_at is not None
        assert untouched.done_at is None
        payload = json.loads(export.read_text(encoding="utf-8"))
        assert payload["rows"] == [{"id": foreign.pk, "mr_url": foreign.mr_url, "done_at": None}]
        assert payload["cleanup_timestamp"] == foreign.done_at.isoformat()

    def test_manifest_count_or_authorship_mismatch_aborts_without_writes(self, tmp_path: Path) -> None:
        row = _post(4)
        missing = tmp_path / "missing.json"
        missing.write_text(json.dumps({"row_ids": [row.pk, 999999]}), encoding="utf-8")
        with patch(f"{_COMMAND}._owner_authorship", return_value=False), pytest.raises(CommandError, match="manifest"):
            call_command("retire_foreign_review_requests", "--manifest", str(missing), "--apply")
        row.refresh_from_db()
        assert row.done_at is None

        retired = _post(40, done=True)
        retired_manifest = _manifest(tmp_path / "retired.json", retired)
        with (
            patch(f"{_COMMAND}._owner_authorship", return_value=False),
            pytest.raises(CommandError, match="state mismatch"),
        ):
            call_command("retire_foreign_review_requests", "--manifest", str(retired_manifest))

        manifest = _manifest(tmp_path / "unknown.json", row)
        with patch(f"{_COMMAND}._owner_authorship", return_value=None), pytest.raises(CommandError, match="authorship"):
            call_command("retire_foreign_review_requests", "--manifest", str(manifest), "--apply")
        row.refresh_from_db()
        assert row.done_at is None

        with (
            patch(f"{_COMMAND}._owner_authorship", return_value=True),
            pytest.raises(CommandError, match="owner-authored"),
        ):
            call_command("retire_foreign_review_requests", "--manifest", str(manifest), "--apply")
        row.refresh_from_db()
        assert row.done_at is None

    def test_apply_is_idempotent_and_rollback_restores_original_state(self, tmp_path: Path) -> None:
        row = _post(5)
        manifest = _manifest(tmp_path / "manifest.json", row)
        export = tmp_path / "originals.json"
        with patch(f"{_COMMAND}._owner_authorship", return_value=False):
            call_command(
                "retire_foreign_review_requests",
                "--manifest",
                str(manifest),
                "--export",
                str(export),
                "--apply",
            )
            row.refresh_from_db()
            first_stamp = row.done_at
            call_command(
                "retire_foreign_review_requests",
                "--manifest",
                str(manifest),
                "--export",
                str(export),
                "--apply",
            )

        row.refresh_from_db()
        assert row.done_at == first_stamp

        call_command("retire_foreign_review_requests", "--manifest", str(export), "--rollback")
        row.refresh_from_db()
        assert row.done_at is None
