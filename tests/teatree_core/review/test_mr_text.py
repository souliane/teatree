"""A merge request's text is written from its branch's whole change against the freshly fetched target.

The story: two commits made user-facing actions wait for a confirmed server answer, then a minor last commit typed
their signatures and said "No behaviour change". The text must not be that last commit's.
"""

import shutil
import subprocess
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.management.commands._pr_preview import ship_preview
from teatree.core.models import ConfigSetting, Ticket, Worktree
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.review.branch_change import read_branch_change
from teatree.core.review.mr_text import (
    MrTextRefusedError,
    TextRequest,
    checked_text,
    hook_text,
    ship_text,
    whole_change_brief_lines,
)
from teatree.core.review.mr_text_record import WrittenText
from teatree.core.runners.ship import PrSpecContext, ShipExecutor
from tests.teatree_core.conftest import CommandOverlay

_GIT = shutil.which("git") or "git"
_OVERLAYS = {"test": CommandOverlay()}
SECTIONS: dict[str, str] = {
    "Testing": "None — no new tests.",
    "Configuration": "This change needs no configuration.",
}
OWN = (
    "feat: actions wait for a confirmed server answer",
    "feat: filters wait for a confirmed server answer",
    "fix: type the action and filter signatures this fix touches",
)
TARGET_ONLY = "chore: unrelated work on the target"
ISSUE_TITLE = "feat: user-facing actions wait for a confirmed server answer"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run([_GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str, text: str, message: str, body: str = "") -> None:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-m", message, *(("-m", body) if body else ()))


def _clone(bare: Path, path: Path) -> Path:
    _git(bare.parent, "clone", str(bare), str(path))
    _git(path, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(path, "config", "user.name", "Tester")
    return path


def build_story_branch(tmp_path: Path) -> Path:
    """``feature`` in a clone whose ``origin/main`` is stale: the target moved and the branch merged it unseen."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(seed, "config", "user.name", "Tester")
    _commit(seed, "README", "base\n", "initial")
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(bare))
    work = _clone(bare, tmp_path / "work")
    other = _clone(bare, tmp_path / "other")
    _commit(other, "other.txt", "elsewhere\n", TARGET_ONLY)
    _git(other, "push", "origin", "main")

    stale = _git(work, "rev-parse", "origin/main")
    _git(work, "checkout", "-b", "feature")
    _commit(work, "actions.py", "await confirmed()\n", OWN[0])
    _git(work, "fetch", "origin", "main:refs/side/moved")
    _git(work, "merge", "--no-edit", "refs/side/moved")
    _git(work, "update-ref", "refs/remotes/origin/main", stale)
    _commit(work, "filters.py", "await confirmed()\n", OWN[1])
    _commit(work, "actions.py", "async def act() -> None: ...\n", OWN[2], "No behaviour change.")
    return work


@pytest.fixture
def story(tmp_path: Path) -> Path:
    return build_story_branch(tmp_path)


def test_the_stale_tracking_ref_would_let_a_target_commit_in(story: Path) -> None:
    assert TARGET_ONLY in _git(story, "log", "--format=%s", "origin/main..feature")


def test_the_whole_change_is_every_own_commit_against_the_freshly_fetched_target(story: Path) -> None:
    change = read_branch_change(str(story), "feature", "origin/main")

    assert change.base == _git(story, "merge-base", _git(story.parent / "remote.git", "rev-parse", "main"), "feature")
    assert change.subjects == OWN
    assert set(change.paths) == {"actions.py", "filters.py"}
    assert change.head == _git(story, "rev-parse", "feature")


def test_a_stacked_target_is_read_where_the_push_goes_not_from_its_tracking_ref(story: Path) -> None:
    other = story.parent / "other"
    _git(other, "checkout", "-b", "release")
    _commit(other, "release.txt", "cut\n", "chore: cut the release")
    _git(other, "push", "origin", "release")
    _git(story, "update-ref", "refs/remotes/origin/release", _git(story, "rev-parse", "main"))

    change = read_branch_change(str(story), "feature", "origin/release")

    assert change.base == _git(story, "merge-base", _git(other, "rev-parse", "release"), "feature")
    assert change.subjects == OWN


def test_a_fetch_address_naming_another_repository_reads_no_merge_base(story: Path) -> None:
    pushed = _git(story, "remote", "get-url", "--push", "origin")
    elsewhere = story.parent / "elsewhere.git"
    _git(story.parent, "clone", "--bare", str(story.parent / "remote.git"), str(elsewhere))
    _git(story, "remote", "set-url", "origin", str(elsewhere))
    _git(story, "remote", "set-url", "--push", "origin", pushed)

    change = read_branch_change(str(story), "feature", "origin/main")

    assert (change.base, change.commits, change.paths) == ("", (), ())
    assert change.checked() == "no merge base of feature with origin/main could be read"


class TestTheShipTextComesFromTheWholeChange(TestCase):
    SECTIONS: ClassVar[dict[str, str]] = SECTIONS

    @pytest.fixture(autouse=True)
    def _story(self, tmp_path: Path) -> None:
        self.repo = build_story_branch(tmp_path)

    def setUp(self) -> None:
        ConfigSetting.objects.set_value("mr_description_sections", self.SECTIONS)
        self.ticket = Ticket.objects.create(
            overlay="test", issue_url="https://example.com/issues/5", extra={"issue_title": ISSUE_TITLE}
        )
        self.worktree = Worktree.objects.create(
            ticket=self.ticket,
            overlay="test",
            repo_path=str(self.repo),
            branch="feature",
            extra={"worktree_path": str(self.repo)},
        )
        discovery = patch("teatree.core.overlay_loader._discover_overlays", return_value=_OVERLAYS)
        discovery.start()
        self.addCleanup(discovery.stop)

    def _shipped(self) -> tuple[str, str]:
        context = PrSpecContext(str(self.repo), "feature", self.ticket.extra or {})
        spec = ShipExecutor.build_pr_spec(self.ticket, MagicMock(), context)
        return spec.title, spec.description

    def _request(self, *, close_ticket: bool = True) -> TextRequest:
        overlay = get_overlay_for_ticket(self.ticket)
        return TextRequest(str(self.repo), "feature", self.ticket, overlay, close_ticket)

    def test_the_title_and_description_are_not_the_last_commits(self) -> None:
        title, description = self._shipped()

        assert title == ISSUE_TITLE
        assert all(subject in description for subject in OWN)
        assert TARGET_ONLY not in description
        assert "No behaviour change" not in description

    def test_no_section_carries_the_instance_line_and_each_says_what_was_read(self) -> None:
        _title, description = self._shipped()

        assert all(line not in description for line in self.SECTIONS.values())
        for section in ("Why", *self.SECTIONS):
            _, _, after = description.partition(f"## {section}\n")
            assert after.startswith("Not judged when this text was written: it read 3 commits and 2 changed files")

    def test_a_section_the_change_must_write_is_never_filled_in_and_a_text_without_it_is_refused(self) -> None:
        written = next(iter(self.SECTIONS))
        ConfigSetting.objects.set_value("mr_description_sections", {**self.SECTIONS, written: ""})
        request = self._request(close_ticket=False)

        text = hook_text(request)

        assert f"## {written}" not in text.description
        with pytest.raises(MrTextRefusedError, match=f"no '## {written}' section written for this change"):
            checked_text(text, request.overlay, repo="")

    def test_a_section_the_change_wrote_passes_its_check(self) -> None:
        written = next(iter(self.SECTIONS))
        ConfigSetting.objects.set_value("mr_description_sections", {**self.SECTIONS, written: ""})
        head = _git(self.repo, "rev-parse", "feature")
        body = f"## What\nActions wait.\n\n## Why\nA lost answer showed success.\n\n## {written}\nNone of it changes."
        WrittenText(ISSUE_TITLE, body, head).record(self.ticket, "feature")
        request = self._request(close_ticket=False)

        text = checked_text(hook_text(request), request.overlay, repo="")

        assert "None of it changes." in text.description

    def test_the_dry_run_shows_the_text_that_ships(self) -> None:
        shipped = self._shipped()

        assert ship_preview(self.ticket, self.worktree)[1:] == shipped

    def test_the_runs_own_text_is_used_while_it_covers_the_head_and_is_finished_like_any_other(self) -> None:
        head = _git(self.repo, "rev-parse", "feature")
        body = "## What\nActions and filters wait.\n\nCloses #77\n\n## Why\nA lost answer showed success."
        WrittenText("feat: wait for the answer", body, head).record(self.ticket, "feature")

        for text in (ship_text(self._request(close_ticket=False)), hook_text(self._request(close_ticket=False))):
            assert text.title == "feat: wait for the answer"
            assert "Relates to #77" in text.description
            assert "Closes #77" not in text.description
            assert "A lost answer showed success." in text.description

    def test_the_runs_text_survives_a_re_authored_head_on_a_renamed_branch(self) -> None:
        head, tree = _git(self.repo, "rev-parse", "feature"), _git(self.repo, "rev-parse", "feature^{tree}")
        WrittenText("feat: wait for the answer", "## What\nActions wait.", head, tree).record(self.ticket, "feature")
        identity = ("-c", "user.name=Factory", "-c", "user.email=f@e.st")  # privacy-scan:allow synthetic fixture
        _git(self.repo, *identity, "commit", "--amend", "--no-edit", "--reset-author")
        _git(self.repo, "branch", "-m", "feature", "factory/5-feature")
        overlay = get_overlay_for_ticket(self.ticket)
        request = TextRequest(str(self.repo), "factory/5-feature", self.ticket, overlay, close_ticket=True)

        for text in (ship_text(request), hook_text(request)):
            assert text.title == "feat: wait for the answer"
            assert "Actions wait." in text.description

    def test_a_later_commit_makes_the_runs_text_stale_and_the_whole_change_is_listed_again(self) -> None:
        head = _git(self.repo, "rev-parse", "feature")
        WrittenText("feat: wait", "## What\nthe run's own words", head).record(self.ticket, "feature")
        _commit(self.repo, "widget.py", "x\n", "feat: the widget waits too")

        text = ship_text(self._request())

        assert text.title == ISSUE_TITLE
        assert "feat: the widget waits too" in text.description
        assert "the run's own words" not in text.description

    def test_the_shipping_brief_names_every_section_and_its_line(self) -> None:
        brief = "\n".join(whole_change_brief_lines(get_overlay_for_ticket(self.ticket)))

        assert "never from one commit" in brief
        assert all(section in brief and line in brief for section, line in self.SECTIONS.items())
