# test-path: cross-cutting
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from scripts.hooks import check_docs_refresh_scope
from scripts.hooks.check_docs_refresh_scope import batch_for_checkout, check_checkout
from teatree.core.models import Ticket, Worktree
from teatree.docs_refresh_batch import DocsRefreshBatch, build_batch
from teatree.quality.docs_history import StalePage
from teatree.quality.docs_map import MAP_PATH, load_map
from teatree.utils.work_tree import WorkTreeError
from tests.factories import TaskFactory, TicketFactory, WorktreeFactory


def git(root: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(
        [shutil.which("git") or "/usr/bin/git", "-C", str(root), *args],
        check=True,
        text=True,
        capture_output=True,
        env=env,
    ).stdout.strip()


@pytest.fixture
def refresh_checkout(tmp_path: Path) -> tuple[Path, DocsRefreshBatch]:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    git(tmp_path, "remote", "add", "origin", "https://github.com/acme/widget.git")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/page.md").write_text("# Page\n\nChecked explanation.\n")
    (tmp_path / "docs/other.md").write_text("# Other\n")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/run.sh").write_text("echo ok\n")
    (tmp_path / "tools/link-me").write_text("docs/page.md")
    (tmp_path / MAP_PATH).write_text(
        '[[page]]\npath="docs/page.md"\ntitle="Page"\nsummary="Purpose"\n'
        'covers=["src/**"]\ngenerated=[]\nreviewed_at="unreviewed"\n'
    )
    git(tmp_path, "add", "docs", "tools")
    git(tmp_path, "commit", "-qm", "fixture: initial documentation")
    base = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", base)
    page = load_map(tmp_path).pages[0]
    batch = build_batch(tmp_path, [StalePage(page, (), 0, None, "unreviewed")])
    git(tmp_path, "checkout", "-qb", "docs-refresh/" + batch["batch_id"])
    return tmp_path, batch


def test_selected_page_and_frozen_base_stamp_pass_both_diffs(refresh_checkout: tuple[Path, DocsRefreshBatch]) -> None:
    root, batch = refresh_checkout
    (root / "docs/page.md").write_text("# Page\n\nNew checked explanation.\n")
    mapping = root / MAP_PATH
    mapping.write_text(mapping.read_text().replace("unreviewed", batch["main_sha"]))
    git(root, "add", "docs/page.md", MAP_PATH)
    assert check_checkout(root, batch) == []
    git(root, "commit", "-qm", "docs: refresh selected page")
    assert check_checkout(root, batch) == []


def test_forbidden_page_is_caught_staged_then_cumulatively(refresh_checkout: tuple[Path, DocsRefreshBatch]) -> None:
    root, batch = refresh_checkout
    (root / "docs/other.md").write_text("# Other\n\nAn unrelated edit.\n")
    git(root, "add", "docs/other.md")
    assert any("docs/other.md" in finding for finding in check_checkout(root, batch))
    git(root, "commit", "-qm", "docs: unrelated change")
    assert any("docs/other.md" in finding for finding in check_checkout(root, batch))


def test_rename_and_deletion_cannot_escape_scope(refresh_checkout: tuple[Path, DocsRefreshBatch]) -> None:
    root, batch = refresh_checkout
    git(root, "mv", "docs/page.md", "docs/renamed.md")
    findings = check_checkout(root, batch)
    assert any("docs/page.md" in finding for finding in findings)
    assert any("docs/renamed.md" in finding for finding in findings)


def test_a_staged_submodule_entry_is_refused(refresh_checkout: tuple[Path, DocsRefreshBatch]) -> None:
    root, batch = refresh_checkout
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},vendor/sub")
    assert any("vendor/sub" in finding for finding in check_checkout(root, batch))


def test_a_mode_only_change_on_a_non_doc_file_is_refused(refresh_checkout: tuple[Path, DocsRefreshBatch]) -> None:
    root, batch = refresh_checkout
    git(root, "update-index", "--chmod=+x", "tools/run.sh")
    assert any("tools/run.sh" in finding for finding in check_checkout(root, batch))
    git(root, "commit", "-qm", "tools: make the script executable")
    assert any("tools/run.sh" in finding for finding in check_checkout(root, batch))


@pytest.mark.parametrize("path", ["docs/page.md", "tools/link-me"])
def test_a_regular_file_replaced_by_a_symlink_is_refused(
    refresh_checkout: tuple[Path, DocsRefreshBatch], path: str
) -> None:
    root, batch = refresh_checkout
    target = (root / path).read_text() if path == "tools/link-me" else "elsewhere.md"
    (root / path).unlink()
    (root / path).symlink_to(target)
    git(root, "add", path)
    assert any(path in finding for finding in check_checkout(root, batch))


def test_changed_content_git_cannot_read_is_refused_not_treated_as_clean(
    refresh_checkout: tuple[Path, DocsRefreshBatch],
) -> None:
    root, batch = refresh_checkout
    old = git(root, "rev-parse", "HEAD:docs/page.md")
    (root / "docs/page.md").write_text("# Page\n\nChanged after the review.\n")
    git(root, "add", "docs/page.md")
    git(root, "commit", "-qm", "docs: change the selected page")
    new = git(root, "rev-parse", "HEAD:docs/page.md")
    for blob in (old, new):
        (root / ".git/objects" / blob[:2] / blob[2:]).unlink()
    assert any("docs/page.md" in finding for finding in check_checkout(root, batch))


@pytest.mark.parametrize("batch", [None, {}, {"version": 1, "main_sha": "a" * 40, "pages": []}])
def test_scope_loader_rejects_missing_or_unsafe_batch_before_git(tmp_path: Path, batch: object) -> None:
    with pytest.raises((ValueError, TypeError)):
        check_checkout(tmp_path, batch)


class TestScopeTicketCustody(TestCase):
    @pytest.fixture(autouse=True)
    def checkout(self, refresh_checkout: tuple[Path, DocsRefreshBatch]) -> Iterator[None]:
        self.root, self.batch = refresh_checkout
        self.ticket = TicketFactory(
            overlay="example",
            issue_url=f"docs-refresh://example/{self.batch['batch_id']}",
            extra={"docs_refresh_batch": self.batch},
        )
        self.worktree = WorktreeFactory(
            ticket=self.ticket,
            repo_path="acme/widget",
            branch="docs-refresh/" + self.batch["batch_id"],
            extra={"worktree_path": str(self.root)},
        )
        TaskFactory(ticket=self.ticket, phase="docs_refresh")
        yield
        self.ticket.delete()

    def test_hook_reloads_durable_ticket_batch_without_signal_input(self) -> None:
        assert batch_for_checkout(self.root) == self.batch

    def test_a_git_failure_reading_the_changes_holds_instead_of_raising(self) -> None:
        with patch.object(check_docs_refresh_scope, "check_checkout", side_effect=WorkTreeError("git failed")):
            assert check_docs_refresh_scope.main(["--root", str(self.root)]) == 1

    def test_the_check_rejects_an_outside_edit(self) -> None:
        assert check_docs_refresh_scope.main(["--root", str(self.root)]) == 0
        (self.root / "docs/other.md").write_text("# Other\n\nUnselected edit.\n")
        git(self.root, "add", "docs/other.md")
        assert check_docs_refresh_scope.main(["--root", str(self.root)]) == 1

    def test_hook_rejects_missing_malformed_and_mismatched_durable_input(self) -> None:
        assert batch_for_checkout(self.root) == self.batch
        for raw in (None, {}, {**self.batch, "version": 2}, {**self.batch, "repository": "other/repository"}):
            with self.subTest(batch=raw):
                Ticket.objects.filter(pk=self.ticket.pk).update(extra={"docs_refresh_batch": raw})
                with pytest.raises((ValueError, TypeError)):
                    batch_for_checkout(self.root)

    def test_hook_rejects_another_branch_or_changed_frozen_map(self) -> None:
        assert batch_for_checkout(self.root) == self.batch
        Worktree.objects.filter(pk=self.worktree.pk).update(branch="docs-refresh/other")
        with pytest.raises(ValueError, match="branch"):
            batch_for_checkout(self.root)
        Worktree.objects.filter(pk=self.worktree.pk).update(branch="docs-refresh/" + self.batch["batch_id"])
        mapping = self.root / MAP_PATH
        mapping.write_text(mapping.read_text().replace('title="Page"', 'title="Different"'))
        with pytest.raises(ValueError, match="map selection changed"):
            batch_for_checkout(self.root)
