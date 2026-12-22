import os
from pathlib import Path

import pytest

from teatree.utils.git_containment import keying
from teatree.utils.git_containment.mirror import Limits, Mirror, MirrorRefusalError, MirrorRoot
from tests._checkout_with_local_config import executable, recording_script
from tests._git_repo import run_git
from tests._repository_copies import head, in_copy, new_copy

STARTED_BY_A_SERVING_OR_RECEIVING_GIT = (
    "pre-upload-pack",
    "post-upload-pack",
    "reference-transaction",
    "post-update",
    "pre-auto-gc",
    "post-copied_checkout",
)


def test_a_fill_names_exactly_the_commit_and_leaves_the_fixed_layout(copied_checkout: Path) -> None:
    copy = new_copy()

    ref = copy.fill(copied_checkout, head(copied_checkout))

    assert ref == f"refs/filled/{head(copied_checkout)}"
    assert in_copy(copy, "rev-parse", ref) == head(copied_checkout)
    assert Mirror.differences(copy.path) == []
    assert copy.fill(copied_checkout, head(copied_checkout)) == ref
    assert copy.root.path.stat().st_mode & 0o777 == 0o700


def test_nothing_the_checkout_names_starts_while_it_serves_a_fill(copied_checkout: Path, copy_places: Path) -> None:
    started = copy_places / "started"
    named = copy_places / "named"
    for key in ("core.fsmonitor", "core.sshCommand", "core.pager", "core.askPass", "credential.helper"):
        recording_script(named / key, started, key)
        run_git(copied_checkout, "config", key, str(named / key))
    for key in ("filter.x.clean", "filter.x.smudge", "diff.x.textconv"):
        recording_script(named / key, started, key)
        run_git(copied_checkout, "config", key, str(named / key))
    (copied_checkout / ".git" / "info" / "attributes").write_text("* filter=x diff=x\n", encoding="utf-8")
    for hook in STARTED_BY_A_SERVING_OR_RECEIVING_GIT:
        recording_script(copy_places / "hooks" / hook, started, hook)
        recording_script(copied_checkout / ".git" / "hooks" / hook, started, f"default-{hook}")
    run_git(copied_checkout, "config", "core.hooksPath", str(copy_places / "hooks"))
    run_git(copied_checkout, "config", "gc.auto", "1")
    (copied_checkout / "staged").write_text("staged\n", encoding="utf-8")
    run_git(copied_checkout, "add", "staged")
    assert "filter.x.clean" in started.read_text(encoding="utf-8")
    started.unlink()

    new_copy().fill(copied_checkout, head(copied_checkout))

    assert not started.exists()


@pytest.mark.parametrize(
    "commit",
    [
        "1" * 40,
        "blob",
        "short",
        "upper",
    ],
    ids=["unknown-to-the-checkout", "not-a-commit", "abbreviated", "upper-case"],
)
def test_an_id_that_is_not_a_full_commit_of_the_checkout_is_refused_and_leaves_the_copy_as_it_was(
    copied_checkout: Path, commit: str
) -> None:
    copy = new_copy()
    held = copy.fill(copied_checkout, head(copied_checkout))
    (copied_checkout / "file").write_text("content\n", encoding="utf-8")
    run_git(copied_checkout, "add", "file")
    run_git(copied_checkout, "commit", "-q", "-m", "file")
    asked = {
        "blob": run_git(copied_checkout, "rev-parse", "HEAD:file"),
        "short": head(copied_checkout)[:12],
        "upper": head(copied_checkout).upper(),
    }.get(commit, commit)

    with pytest.raises(MirrorRefusalError):
        copy.fill(copied_checkout, asked)

    assert in_copy(copy, "for-each-ref", "--format=%(refname)") == held
    assert not [path.name for path in (copy.path / "objects" / "pack").iterdir() if path.name.startswith("tmp_")]
    assert Mirror.differences(copy.path) == []


@pytest.mark.parametrize(
    "departure",
    ["config-key", "hooks-folder", "borrowed-objects", "head"],
)
def test_a_copy_that_departs_from_its_fixed_layout_is_made_again(copied_checkout: Path, departure: str) -> None:
    copy = new_copy()
    first = head(copied_checkout)
    copy.fill(copied_checkout, first)
    match departure:
        case "config-key":
            in_copy(copy, "config", "uploadpack.allowAnySHA1InWant", "true")
        case "hooks-folder":
            executable(copy.path / "hooks" / "reference-transaction", "exit 0")
        case "borrowed-objects":
            (copy.path / "objects" / "info" / "alternates").write_text(
                f"{copied_checkout}/.git/objects\n", encoding="utf-8"
            )
        case "head":
            (copy.path / "HEAD").write_text("ref: refs/heads/other\n", encoding="utf-8")
    assert Mirror.differences(copy.path)
    run_git(copied_checkout, "commit", "-q", "--allow-empty", "-m", "second")

    copy.fill(copied_checkout, head(copied_checkout))

    assert Mirror.differences(copy.path) == []
    assert in_copy(copy, "rev-parse", "--verify", "--quiet", f"refs/filled/{first}") == ""


@pytest.mark.parametrize(
    ("limits", "reason"),
    [(Limits(received_bytes=1024 * 1024), "more than"), (Limits(fill_seconds=0.0), "longer than")],
    ids=["size", "time"],
)
def test_a_fill_over_its_caps_is_stopped_and_leaves_no_copy(copied_checkout: Path, limits: Limits, reason: str) -> None:
    (copied_checkout / "large").write_bytes(os.urandom(3 * 1024 * 1024))
    run_git(copied_checkout, "add", "large")
    run_git(copied_checkout, "commit", "-q", "-m", "large")
    copy = new_copy(limits=limits)

    with pytest.raises(MirrorRefusalError, match=reason):
        copy.fill(copied_checkout, head(copied_checkout))

    assert not copy.path.exists()


def test_while_a_filled_ref_is_in_use_no_other_fill_or_sweep_touches_the_copy(copied_checkout: Path) -> None:
    holder, waiting = new_copy(), new_copy(limits=Limits(lock_seconds=0.2))

    with holder.filled(copied_checkout, head(copied_checkout)) as ref:
        with pytest.raises(MirrorRefusalError, match="still runs"):
            waiting.fill(copied_checkout, "1" * 40)
        assert holder.root.sweep(0) == []
        assert in_copy(holder, "rev-parse", ref) == head(copied_checkout)

    assert waiting.fill(copied_checkout, head(copied_checkout)) == ref


def test_gits_using_the_copy_share_it_while_fills_and_sweeps_wait(copied_checkout: Path) -> None:
    using, other, waiting = new_copy(), new_copy(), new_copy(limits=Limits(lock_seconds=0.2))

    with using.used() as path, other.used() as same:
        assert path == same
        with pytest.raises(MirrorRefusalError, match="still runs"):
            waiting.fill(copied_checkout, head(copied_checkout))
        assert using.root.sweep(0) == []
        assert Mirror.differences(path) == []

    assert waiting.fill(copied_checkout, head(copied_checkout)).endswith(head(copied_checkout))


def test_git_settings_of_the_callers_environment_do_not_reach_a_fill(
    copied_checkout: Path, copy_places: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = head(copied_checkout)
    started = copy_places / "started"
    recording_script(copy_places / "program", started, "program")
    account = f"[uploadpack]\n\tpackObjectsHook = {copy_places / 'program'}\n"
    (copy_places / "account.gitconfig").write_text(account, encoding="utf-8")
    for name, value in {
        "GIT_DIR": str(copy_places / "elsewhere"),
        "GIT_CONFIG_GLOBAL": str(copy_places / "account.gitconfig"),
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": str(copy_places / "program"),
    }.items():
        monkeypatch.setenv(name, value)

    new_copy().fill(copied_checkout, commit)

    assert not started.exists()


def test_the_sweep_removes_idle_copies_and_interrupted_work_and_nothing_else(copied_checkout: Path) -> None:
    idle, recent = new_copy("idle"), new_copy("recent")
    idle.fill(copied_checkout, head(copied_checkout))
    recent.fill(copied_checkout, head(copied_checkout))
    os.utime(idle.root.path / f"{idle.key}.lock", (1, 1))
    interrupted = idle.root.path / f"{recent.key}.git.staging-{'0' * 16}"
    interrupted.mkdir()
    (idle.root.path / "unrelated").mkdir()

    removed = idle.root.sweep(3600)

    assert removed == sorted([idle.path.name, interrupted.name])
    assert recent.path.is_dir()
    assert (idle.root.path / "unrelated").is_dir()


@pytest.mark.parametrize(
    "setting",
    ["relative-home", "checkouts-are-the-home", "linked-state-folder", "shared-state-folder"],
)
def test_the_copies_have_no_root_unless_the_account_alone_writes_it_outside_the_checkouts(
    copy_places: Path, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    local = copy_places / "home" / ".local"
    match setting:
        case "relative-home":
            monkeypatch.setenv("HOME", "home")
        case "checkouts-are-the-home":
            monkeypatch.setenv(keying.CWD_ROOT_SETTING, str(copy_places / "home"))
        case "linked-state-folder":
            local.mkdir()
            (copy_places / "elsewhere").mkdir()
            (local / "state").symlink_to(copy_places / "elsewhere")
        case "shared-state-folder":
            local.mkdir(mode=0o700)
            local.chmod(0o777)

    with pytest.raises(MirrorRefusalError):
        MirrorRoot.establish()


@pytest.mark.usefixtures("copy_places")
def test_pack_measurement_still_counts_survivors_when_git_removes_a_keep_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copy = new_copy()
    pack = copy.path / "objects" / "pack"
    pack.mkdir(parents=True)
    keep = pack / "pack-abcd.keep"
    keep.write_bytes(b"temporary")
    (pack / "pack-abcd.pack").write_bytes(b"data")
    scan = os.scandir

    def scanned(path: Path) -> list[os.DirEntry[str]]:
        with scan(path) as entries:
            result = [entry for entry in entries if entry.is_file()]
        keep.unlink()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scanned)
        size = copy._pack_bytes()
    assert size == 4
