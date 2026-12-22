from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.utils.git_containment import mirror
from teatree.utils.git_containment.mirror import MirrorRefusalError
from tests._checkout_with_local_config import recording_script
from tests._control_plane import enter_control_plane
from tests._git_repo import make_git_repo, run_git
from tests._repository_copies import head, new_copy


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("uploadpack.packObjectsHook", "{program}"),
        ("uploadpack.allowAnySHA1InWant", "true"),
        ("transfer.hideRefs", "refs/heads"),
        ("pack.threads", "1"),
        ("feature.experimental", "true"),
        ("include.path", "{program}.gitconfig"),
        ("includeIf.gitdir:/.path", "{program}.gitconfig"),
        ("extensions.partialClone", "origin"),
        ("remote.origin.promisor", "true"),
        ("core.bigFileThreshold", "1k"),
    ],
)
def test_a_setting_the_serving_git_would_honour_refuses_the_fill_before_anything_starts(
    copied_checkout: Path, copy_places: Path, key: str, value: str
) -> None:
    started = copy_places / "started"
    recording_script(copy_places / "program", started, "program")
    run_git(copied_checkout, "config", key, value.format(program=copy_places / "program"))
    copy = new_copy()

    with pytest.raises(MirrorRefusalError, match="would honour"):
        copy.fill(copied_checkout, head(copied_checkout))

    assert not started.exists()
    assert mirror.Mirror.differences(copy.path) == []


@pytest.mark.parametrize(
    "name",
    ["objects/info/alternates", "objects/info/http-alternates", "info/grafts", "shallow", "objects/pack/x.promisor"],
)
def test_a_repository_that_reads_objects_or_history_from_elsewhere_is_refused(
    copied_checkout: Path, copy_places: Path, name: str
) -> None:
    other = make_git_repo(copy_places / "workspace" / "other")
    (copied_checkout / ".git" / name).write_text(f"{other}/.git/objects\n", encoding="utf-8")

    with pytest.raises(MirrorRefusalError, match=r"elsewhere|on demand"):
        new_copy().fill(copied_checkout, head(copied_checkout))


def test_a_checkout_whose_git_directory_is_a_repository_copy_is_refused(
    copied_checkout: Path, copy_places: Path
) -> None:
    filled = new_copy()
    filled.fill(copied_checkout, head(copied_checkout))
    redirected = copy_places / "workspace" / "redirected"
    redirected.mkdir()
    (redirected / ".git").write_text(f"gitdir: {filled.path}\n", encoding="utf-8")

    with pytest.raises(MirrorRefusalError, match="overlaps"):
        new_copy("another").fill(redirected, head(copied_checkout))


@pytest.mark.parametrize(
    ("place", "setting", "refused"),
    [
        ("workspace", "", False),
        ("outside", "", True),
        ("workspace", "pull.rebase", True),
    ],
    ids=["in-the-workspace", "outside-the-workspace", "unlisted-setting"],
)
def test_contained_a_fill_reads_only_workspace_checkouts_whose_settings_the_guard_lists(
    copy_places: Path, monkeypatch: pytest.MonkeyPatch, place: str, setting: str, *, refused: bool
) -> None:
    repository = make_git_repo(copy_places / place / "checkout")
    if setting:
        run_git(repository, "config", setting, "true")
    enter_control_plane(monkeypatch)
    copy = new_copy()

    if refused:
        with pytest.raises(MirrorRefusalError):
            copy.fill(repository, head(repository))
    else:
        assert copy.fill(repository, head(repository))


def test_a_repository_that_changes_while_it_serves_the_fill_is_refused_and_leaves_no_copy(
    copied_checkout: Path, copy_places: Path
) -> None:
    other = make_git_repo(copy_places / "workspace" / "other")
    serve = mirror.run_watched

    def served_then_borrowing(*args: str, **kwargs: object) -> object:
        done = serve(*args, **kwargs)
        borrowed = copied_checkout / ".git" / "objects" / "info" / "alternates"
        borrowed.write_text(f"{other}/.git/objects\n", encoding="utf-8")
        return done

    copy = new_copy()
    with patch.object(mirror, "run_watched", served_then_borrowing), pytest.raises(MirrorRefusalError):
        copy.fill(copied_checkout, head(copied_checkout))

    assert not copy.path.exists()
