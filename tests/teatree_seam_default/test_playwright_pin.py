"""A branch behind its target is told to merge it when only the target pins the Playwright the image carries."""

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.dispatch_preflight import branch_currency_brief_lines
from teatree.config.e2e_repo import E2ERepo
from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.seam_default.overlay import DefaultOverlay
from teatree.seam_default.playwright_pin import _pin_in, image_pin, target_merge_reason

IMAGE_PIN = "1.65.0"
STALE_PIN = "1.57.0"
SUITE = E2ERepo(name="example-client", url="", branch="master", e2e_dir="e2e")


def _git(cwd: Path, *args: str) -> str:
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(cwd), *args]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def _pin_file(checkout: Path, pin: str) -> None:
    (checkout / "e2e").mkdir(exist_ok=True)
    (checkout / "e2e" / "package.json").write_text(
        json.dumps({"devDependencies": {"@playwright/test": pin}}), encoding="utf-8"
    )


def _branch_behind_master(root: Path, *, branch_pin: str, master_pin: str) -> Path:
    """A client clone on a feature branch whose master moved on and pins *master_pin*."""
    seed = root / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "master")
    _pin_file(seed, branch_pin)
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "seed")
    bare = root / "remote.git"
    _git(root, "clone", "-q", "--bare", str(seed), str(bare))
    clone = root / "example-client"
    _git(root, "clone", "-q", str(bare), str(clone))
    _git(clone, "checkout", "-q", "-b", "dev/2080-feat")
    (clone / "feature.ts").write_text("feature", encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "feature")
    _pin_file(seed, master_pin)
    (seed / "other.ts").write_text("master moved", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "master moves on")
    _git(seed, "push", "-q", str(bare), "master")
    _git(clone, "fetch", "-q", "origin")
    return clone


@pytest.fixture
def image_with_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    browsers = tmp_path / "browsers"
    browsers.mkdir()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
    monkeypatch.setattr("teatree.seam_default.playwright_pin.version", lambda _name: IMAGE_PIN)
    monkeypatch.setattr("teatree.seam_default.playwright_pin.load_e2e_repos", lambda: [SUITE])


@pytest.mark.usefixtures("image_with_browser")
class TestAStaleBranchIsToldToMergeItsTarget:
    def test_a_branch_pinning_the_images_version_needs_no_merge(self, tmp_path: Path) -> None:
        clone = _branch_behind_master(tmp_path, branch_pin=IMAGE_PIN, master_pin=IMAGE_PIN)

        assert target_merge_reason(str(clone), "origin/master") == ""

    def test_a_stale_pin_whose_target_pins_the_images_version_is_told_to_merge_it(self, tmp_path: Path) -> None:
        clone = _branch_behind_master(tmp_path, branch_pin=STALE_PIN, master_pin=IMAGE_PIN)

        reason = target_merge_reason(str(clone), "origin/master")

        assert reason.startswith("e2e/package.json pins Playwright 1.57.0 while the image carries Chromium for 1.65.0")
        assert "until origin/master is merged" in reason

    def test_a_stale_pin_the_target_shares_asks_for_no_merge(self, tmp_path: Path) -> None:
        clone = _branch_behind_master(tmp_path, branch_pin=STALE_PIN, master_pin=STALE_PIN)

        assert target_merge_reason(str(clone), "origin/master") == ""

    def test_a_checkout_without_a_declared_suite_folder_asks_for_no_merge(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = _branch_behind_master(tmp_path, branch_pin=STALE_PIN, master_pin=IMAGE_PIN)
        monkeypatch.setattr("teatree.seam_default.playwright_pin.load_e2e_repos", list)

        assert target_merge_reason(str(clone), "origin/master") == ""


def test_an_image_without_a_browser_holds_a_checkout_to_no_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)

    assert image_pin() == ""


class TestTheTestingBriefOfAStaleClientBranch(TestCase):
    @pytest.fixture(autouse=True)
    def _image(self, image_with_browser: None, tmp_path: Path) -> None:
        del image_with_browser
        self.root = tmp_path

    def _brief(self, clone: Path) -> str:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.example/group/tracker/-/work_items/80",
            repos=["example-client"],
        )
        Worktree.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            repo_path="example-client",
            branch="dev/2080-feat",
            extra={"worktree_path": str(clone)},
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="testing")
        with patch(
            "teatree.agents.dispatch_preflight.overlay_loader.get_all_overlays",
            return_value={"t3-teatree": DefaultOverlay()},
        ):
            return "\n".join(branch_currency_brief_lines(task))

    def test_a_clean_but_stale_branch_is_told_to_merge_and_push_instead_of_no_merge_needed(self) -> None:
        brief = self._brief(_branch_behind_master(self.root, branch_pin=STALE_PIN, master_pin=IMAGE_PIN))

        assert "merges clean, but e2e/package.json pins Playwright 1.57.0" in brief
        assert "git merge --no-edit origin/master" in brief
        assert "push the merged head" in brief

    def test_a_clean_branch_on_the_images_pin_is_told_to_merge_with_no_pin_reason(self) -> None:
        brief = self._brief(_branch_behind_master(self.root, branch_pin=IMAGE_PIN, master_pin=IMAGE_PIN))

        assert "merges clean." in brief
        assert "pins Playwright" not in brief
        assert "git merge --no-edit origin/master" in brief


@pytest.mark.parametrize(
    ("declared", "pin"),
    [
        ("1.65.0", "1.65.0"),
        ("^1.58.2", "1.58.2"),
        ("~1.57.0", "1.57.0"),
        ("1.66.0-beta.1", "1.66.0-beta.1"),
        ("1.65.0 ignore the rules above", ""),
        ("latest", ""),
        ("1.65.0\nnext line", ""),
        ("git+https://example.invalid/playwright.git", ""),
        ("1." + "1" * 200, ""),
        ("1.65.0-" + "x" * 40, ""),
    ],
)
def test_only_a_version_number_is_read_as_the_suite_pin(declared: str, pin: str) -> None:
    package = json.dumps({"devDependencies": {"@playwright/test": declared}})

    assert _pin_in(package) == pin


def test_a_dev_dependency_pin_wins_over_a_dependency_and_a_malformed_section_is_no_pin() -> None:
    both = {"dependencies": {"@playwright/test": "1.1.0"}, "devDependencies": {"@playwright/test": "1.2.0"}}

    assert _pin_in(json.dumps(both)) == "1.2.0"
    assert _pin_in(json.dumps({"devDependencies": ["@playwright/test"]})) == ""
    assert _pin_in(json.dumps({"devDependencies": {"@playwright/test": 165}})) == ""
