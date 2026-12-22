"""The ship push that alone opens a merge request updates its branch: one already at its tip takes its target merged in.

Real git under ``tmp_path``: ``origin`` is a bare repository that accepts push options and logs what each push carried.
The push lane is built from the one opening decision; only the forge's request reads are faked, at the code host.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.forge_push import PushOutcome, push_branch
from teatree.core.forge_push_verdict import PushFailure, PushVerdict
from teatree.core.models import Ticket
from teatree.core.push.new_merge_request import NewMergeRequest
from teatree.core.push.opening_commit import NEXT_COMMIT
from teatree.core.review.mr_text import MrText
from teatree.forge_identity.lanes import PushLane
from teatree.forge_identity.merge_request_opening import merge_request_opening
from teatree.started_tickets import push_job
from tests._forge_rules_git_kit import report_the_forge_address
from tests._git_repo import make_git_repo, run_git
from tests._overlay_hooks import stub_overlay
from tests._test_home import home_under

_PRODUCT = "example-group/example-product"
_ADDRESS = f"https://gitlab.com/{_PRODUCT}.git"
_BRANCH = "feature"
_OPENS = NewMergeRequest(target="main", text=MrText("feat: the change", "feat: the change\n\nWhy."))
_SETTLED = "https://gitlab.example/example-group/example-product/-/merge_requests/7"
_OPENED = "https://gitlab.example/example-group/example-product/-/merge_requests/8"


@pytest.fixture(autouse=True)
def _commit_identity_readable(db: None) -> None:
    """The ship step reads the factory's commit identity before every push."""


@pytest.fixture
def origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The bare repository every transfer of the configured forge address reaches."""
    home = home_under(tmp_path)
    redirect = home / ".gitconfig"
    redirect.write_text(f'[url "{tmp_path / "origin.git"}"]\n\tinsteadOf = {_ADDRESS}\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(redirect))
    report_the_forge_address(monkeypatch)
    seed = make_git_repo(tmp_path / "seed")
    remote = tmp_path / "origin.git"
    run_git(tmp_path, "clone", "--quiet", "--bare", str(seed), str(remote))
    run_git(remote, "config", "receive.advertisePushOptions", "true")
    hook = remote / "hooks" / "post-receive"
    hook.write_text(f'#!/bin/sh\nprintf "%s\\n" "${{GIT_PUSH_OPTION_0:-none}}" >> {tmp_path / "pushes.log"}\n')
    hook.chmod(0o755)
    return remote


def _clone(tmp_path: Path, origin: Path, name: str) -> Path:
    checkout = tmp_path / name
    run_git(tmp_path, "clone", "--quiet", str(origin), str(checkout))
    run_git(checkout, "config", "user.name", "Example Admin")
    run_git(checkout, "config", "user.email", "admin@example.test")
    return checkout


def _commit(checkout: Path, name: str, text: str = "the change\n") -> str:
    (checkout / name).write_text(text)
    run_git(checkout, "add", name)
    run_git(checkout, "commit", "-q", "-m", f"feat: {name}")
    return run_git(checkout, "rev-parse", "HEAD")


@pytest.fixture
def clone(tmp_path: Path, origin: Path) -> Path:
    checkout = _clone(tmp_path, origin, "clone")
    run_git(checkout, "checkout", "-q", "-b", _BRANCH)
    _commit(checkout, "change.txt")
    run_git(checkout, "remote", "set-url", "origin", _ADDRESS)
    return checkout


def _already_pushed(clone: Path, tmp_path: Path) -> str:
    run_git(clone, "push", "-q", str(tmp_path / "origin.git"), _BRANCH)
    (tmp_path / "pushes.log").unlink()
    return run_git(clone, "rev-parse", "HEAD")


def _target_moves(tmp_path: Path, origin: Path, name: str, *, file: str = "", text: str = "elsewhere\n") -> str:
    other = _clone(tmp_path, origin, name)
    head = _commit(other, file or f"{name}.txt", text)
    run_git(other, "push", "-q", "origin", "HEAD:main")
    (tmp_path / "pushes.log").unlink()
    return head


def _branch_lands(tmp_path: Path, origin: Path) -> None:
    other = _clone(tmp_path, origin, "landing")
    run_git(other, "fetch", "-q", "origin", _BRANCH)
    run_git(other, "merge", "-q", "--ff-only", "FETCH_HEAD")
    run_git(other, "push", "-q", "origin", "HEAD:main")
    (tmp_path / "pushes.log").unlink()


def _pushes(tmp_path: Path) -> list[str]:
    log = tmp_path / "pushes.log"
    return log.read_text().split() if log.exists() else []


def _remote_tip(clone: Path) -> str:
    listed = run_git(clone, "ls-remote", str(clone.parent / "origin.git"), f"refs/heads/{_BRANCH}")
    return listed.split()[0] if listed else ""


def _lane(repo: str, _forge: str, _remote: str, opens: str) -> PushLane:
    pushed = merge_request_opening(_PRODUCT).opening_push(repo, opens, _PRODUCT)
    return PushLane(
        "a-push-token", "as the admin", pushed.options, push_only_hold=pushed.withheld, merge_from=pushed.merge_from
    )


@contextmanager
def _forge(*, settled: str = "", opened_meanwhile: str = "") -> Iterator[None]:
    host = MagicMock()
    host.fetch_settled_pr_url_for_branch.return_value = settled
    host.fetch_open_pr_url_for_branch.return_value = opened_meanwhile
    seam = MagicMock()
    seam.push_seam.return_value.judged_address.return_value = SimpleNamespace(refusal="", address=None)
    seam.push_seam.return_value.ci_definition_verdict.return_value = PushVerdict(PushFailure.NONE, "")
    with (
        patch("teatree.core.push.judged_push.sandbox", return_value=seam),
        patch("teatree.core.overlay_loader.get_all_overlays", return_value={"example": stub_overlay(push_lane=_lane)}),
        patch("teatree.forge_identity.merge_request_opening.new_merge_request", return_value=_OPENS),
        patch("teatree.core.push.opening_commit.code_host_for_repo_from_overlay", return_value=host),
        patch("teatree.core.backend_factory.code_host_for_repo_from_overlay", return_value=host),
    ):
        yield


def _ship(clone: Path, *, settled: str = "", opened_meanwhile: str = "") -> PushOutcome:
    with _forge(settled=settled, opened_meanwhile=opened_meanwhile):
        return push_branch(repo=clone, branch=_BRANCH, ship_opens_pr=True)


class TestTheOpeningPushUpdatesItsBranch:
    def test_a_branch_new_to_the_remote_opens_with_its_one_push_and_no_merge(self, clone: Path, tmp_path: Path) -> None:
        head = run_git(clone, "rev-parse", "HEAD")

        outcome = _ship(clone)

        assert outcome.ok, outcome.detail
        assert (outcome.pushed_sha, outcome.opening_merge, outcome.push_only_hold) == (head, "", "")
        assert _pushes(tmp_path) == ["merge_request.create"]

    def test_a_branch_at_its_tip_with_its_target_ahead_gets_a_merge_commit_that_opens(
        self, clone: Path, tmp_path: Path, origin: Path
    ) -> None:
        head = _already_pushed(clone, tmp_path)
        target = _target_moves(tmp_path, origin, "elsewhere")

        outcome = _ship(clone)

        merged = run_git(clone, "rev-parse", "HEAD")
        assert outcome.ok, outcome.detail
        assert (outcome.pushed_sha, outcome.opening_merge, _remote_tip(clone)) == (merged, merged, merged)
        assert run_git(clone, "rev-list", "--parents", "-n", "1", merged).split()[1:] == [head, target]
        assert _pushes(tmp_path) == ["merge_request.create"]

    def test_nothing_to_merge_holds_and_the_next_target_move_opens_it(
        self, clone: Path, tmp_path: Path, origin: Path
    ) -> None:
        head = _already_pushed(clone, tmp_path)

        waiting = _ship(clone)
        _target_moves(tmp_path, origin, "later")
        opened = _ship(clone)

        assert waiting.ok, waiting.detail
        assert (waiting.push_only_hold, waiting.opening_merge, waiting.pushed_sha) == (NEXT_COMMIT, "", head)
        assert opened.ok, opened.detail
        assert opened.opening_merge == opened.pushed_sha != head
        assert _pushes(tmp_path) == ["merge_request.create"]


class TestAPushOpensNoRequestForWorkAlreadySettled:
    def test_a_closed_or_merged_request_opens_nothing_and_merges_nothing(
        self, clone: Path, tmp_path: Path, origin: Path
    ) -> None:
        head = _already_pushed(clone, tmp_path)
        _target_moves(tmp_path, origin, "elsewhere")

        outcome = _ship(clone, settled=_SETTLED)

        assert outcome.ok, outcome.detail
        assert f"a person: {_SETTLED}" in str(outcome.push_only_hold)
        assert (outcome.opening_merge, run_git(clone, "rev-parse", "HEAD"), _remote_tip(clone)) == ("", head, head)
        assert _pushes(tmp_path) == []

    def test_a_new_commit_beside_a_settled_request_is_pushed_without_opening_one(
        self, clone: Path, tmp_path: Path
    ) -> None:
        _already_pushed(clone, tmp_path)
        follow_up = _commit(clone, "follow-up.txt")

        outcome = _ship(clone, settled=_SETTLED)

        assert outcome.ok, outcome.detail
        assert f"a person: {_SETTLED}" in str(outcome.push_only_hold)
        assert (outcome.pushed_sha, _remote_tip(clone)) == (follow_up, follow_up)
        assert _pushes(tmp_path) == ["none"]

    def test_a_branch_the_target_already_holds_opens_nothing_and_merges_nothing(
        self, clone: Path, tmp_path: Path, origin: Path
    ) -> None:
        head = _already_pushed(clone, tmp_path)
        _branch_lands(tmp_path, origin)
        _target_moves(tmp_path, origin, "after")

        outcome = _ship(clone)

        assert outcome.ok, outcome.detail
        assert "already in main" in str(outcome.push_only_hold)
        assert (outcome.opening_merge, run_git(clone, "rev-parse", "HEAD"), _remote_tip(clone)) == ("", head, head)
        assert _pushes(tmp_path) == []

    def test_a_branch_whose_change_the_target_holds_under_another_commit_opens_nothing(
        self, clone: Path, tmp_path: Path, origin: Path
    ) -> None:
        head = _already_pushed(clone, tmp_path)
        _target_moves(tmp_path, origin, "squashed", file="change.txt", text="the change\n")

        outcome = _ship(clone)

        assert outcome.ok, outcome.detail
        assert "already in main" in str(outcome.push_only_hold)
        assert (outcome.opening_merge, run_git(clone, "rev-parse", "HEAD"), _remote_tip(clone)) == ("", head, head)
        assert _pushes(tmp_path) == []


class TestTheOpeningMergeStaysOnlyOncePushed:
    def test_a_refused_push_takes_its_merge_commit_back_out_of_the_checkout(
        self, clone: Path, tmp_path: Path, origin: Path
    ) -> None:
        head = _already_pushed(clone, tmp_path)
        _target_moves(tmp_path, origin, "elsewhere")
        refusing = origin / "hooks" / "pre-receive"
        refusing.write_text("#!/bin/sh\nexit 1\n")
        refusing.chmod(0o755)

        outcome = _ship(clone)

        assert not outcome.ok
        assert (run_git(clone, "rev-parse", "HEAD"), _remote_tip(clone)) == (head, head)
        assert run_git(clone, "status", "--porcelain") == ""

    def test_a_request_opened_while_the_push_was_checked_takes_the_merge_back_and_opens_nothing(
        self, clone: Path, tmp_path: Path, origin: Path
    ) -> None:
        head = _already_pushed(clone, tmp_path)
        _target_moves(tmp_path, origin, "elsewhere")

        outcome = _ship(clone, opened_meanwhile=_OPENED)

        assert outcome.ok, outcome.detail
        assert _OPENED in str(outcome.push_only_hold)
        assert (outcome.opening_merge, run_git(clone, "rev-parse", "HEAD"), _remote_tip(clone)) == ("", head, head)
        assert _pushes(tmp_path) == []


class TestThePushJobKeepsTheHold:
    def test_a_push_that_opened_nothing_records_why_on_the_job(self, clone: Path, tmp_path: Path) -> None:
        head = _already_pushed(clone, tmp_path)
        ticket = Ticket.objects.create(overlay="example")
        request = push_job.Request(path=str(clone), branch=_BRANCH, sha=head)

        with _forge():
            [pushed] = push_job.push_now(ticket.pk, [request])["pushes"]

        assert (pushed["landed"], pushed["pushed_sha"]) == (True, head)
        assert NEXT_COMMIT in pushed["notes"]
        assert _pushes(tmp_path) == []
