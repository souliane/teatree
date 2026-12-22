import os
import subprocess
from pathlib import Path

import pytest

from teatree.deploy_roles import ROLE_SETTING
from teatree.utils.git_containment import control_plane, mirror
from teatree.utils.git_containment.argv import Hooks
from teatree.utils.git_containment.judged_config import COMMON_DIRECTORY
from teatree.utils.git_read_lane import GitHubReadLane
from teatree.utils.run import CommandFailedError, CompletedProcess, run_allowed_to_fail, run_checked
from tests._checkout_with_local_config import executable, recording_script
from tests._control_plane import enter_control_plane
from tests._git_repo import git_identity_env, make_git_repo, run_git
from tests._repository_copies import head, new_copy

FSMONITOR_OFF = ["-c", "core.fsmonitor=false"]
HOOKS_OFF = ["-c", "core.hooksPath=/dev/null"]
NO_HELPER = ["-c", "credential.helper="]


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        (
            ["git", "-C", "r", "-c", "a=b", "status"],
            ["git", "-C", "r", "-c", "a=b", *FSMONITOR_OFF, *HOOKS_OFF, "status"],
        ),
        (
            ["git", "--no-optional-locks", "-C", "r", "fetch"],
            ["git", "--no-optional-locks", "-C", "r", *FSMONITOR_OFF, *HOOKS_OFF, "fetch"],
        ),
        (["git", "-C", "commit", "status"], ["git", "-C", "commit", *FSMONITOR_OFF, *HOOKS_OFF, "status"]),
        (["/usr/bin/git", "status"], ["/usr/bin/git", *FSMONITOR_OFF, *HOOKS_OFF, "status"]),
        (["git"], ["git", *FSMONITOR_OFF, *HOOKS_OFF]),
        (
            ["git", "-C", "r", "config", "--get", "core.hooksPath"],
            ["git", "-C", "r", *FSMONITOR_OFF, "config", "--get", "core.hooksPath"],
        ),
        (
            ["git", "-C", "r", "rev-parse", "--git-path", "hooks"],
            ["git", "-C", "r", *FSMONITOR_OFF, "rev-parse", "--git-path", "hooks"],
        ),
    ],
    ids=[
        "value-options-skipped",
        "flag-options-skipped",
        "verb-name-as-option-value",
        "path-form-leader",
        "bare-git",
        "config-reader",
        "rev-parse-reader",
    ],
)
def test_uncontained_pins_switch_off_the_monitor_and_every_hook_but_on_the_gate_verbs(
    cmd: list[str], expected: list[str]
) -> None:
    assert control_plane.Pins.argv(cmd) == expected


@pytest.mark.parametrize("verb", ["commit", "merge", "pull", "push"])
def test_uncontained_gate_verbs_keep_the_preflighted_hooks_and_refuse_without_one(verb: str) -> None:
    assert control_plane.Pins.argv(["git", "-C", "r", verb], hooks_path="/trusted/hooks") == [
        "git",
        "-C",
        "r",
        *FSMONITOR_OFF,
        "-c",
        "core.hooksPath=/trusted/hooks",
        verb,
    ]
    with pytest.raises(ValueError, match="preflighted hooks path"):
        control_plane.Pins.argv(["git", verb])


@pytest.mark.parametrize(
    "cmd", [["echo", "status"], ["git-lfs", "status"], ["uv", "run", "git"], []], ids=["echo", "git-lfs", "uv", "empty"]
)
def test_a_command_that_is_not_git_leaves_unchanged(cmd: list[str]) -> None:
    assert control_plane.prepare(cmd, env=None, cwd=None, timeout=3.0) == control_plane.PreparedGit(
        list(cmd), None, 3.0
    )


@pytest.fixture
def contained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    enter_control_plane(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    return make_git_repo(tmp_path / "checkout")


def _git(
    repo: Path,
    *args: str,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
    hooks: Hooks | None = None,
) -> CompletedProcess[str]:
    argv = ["git", *NO_HELPER, *args]
    return run_allowed_to_fail(
        argv if hooks is None else hooks.on(argv),
        cwd=repo,
        env={**git_identity_env(), **(env or {})},
        stdin_text=stdin_text,
        expected_codes=None,
    )


def _fired(marker: Path) -> list[str]:
    return marker.read_text(encoding="utf-8").split() if marker.exists() else []


@pytest.mark.parametrize("verb", [["status"], ["add", "f.txt"], ["checkout", "-q", "-b", "side"], ["stash"]])
def test_a_driver_monitor_or_hook_the_checkout_names_never_runs(
    contained: Path, tmp_path: Path, verb: list[str]
) -> None:
    marker = tmp_path / "marker"
    for name in ("clean", "smudge", "fsmonitor", "post-checkout"):
        recording_script(tmp_path / f"{name}.sh", marker, name)
    run_git(contained, "config", "filter.local.clean", str(tmp_path / "clean.sh"))
    run_git(contained, "config", "filter.local.smudge", str(tmp_path / "smudge.sh"))
    run_git(contained, "config", "core.fsmonitor", str(tmp_path / "fsmonitor.sh"))
    executable(contained / ".git" / "hooks" / "post-checkout", f"echo post-checkout >> '{marker}'")
    (contained / ".git" / "info" / "attributes").write_text("*.txt filter=local\n", encoding="utf-8")
    (contained / "f.txt").write_text("changed\n", encoding="utf-8")

    done = _git(contained, *verb)

    assert done.returncode == 0, done.stderr
    assert _fired(marker) == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("url.https://elsewhere.invalid/.insteadOf", "https://github.com/"),
        ("diff.external", "/bin/true"),
        ("include.path", "{tmp_path}/absent-include"),
    ],
    ids=["url-rewrite", "external-diff", "include"],
)
def test_a_key_outside_the_allowlist_refuses_before_git_starts(
    contained: Path, tmp_path: Path, key: str, value: str
) -> None:
    run_git(contained, "config", key, value.format(tmp_path=tmp_path))

    done = _git(contained, "status")

    assert done.returncode == control_plane.REFUSED_STATUS
    assert key.lower().rsplit(".", 1)[-1] in done.stderr.lower()


@pytest.fixture
def gated(contained: Path, tmp_path: Path) -> tuple[Path, Path]:
    marker = tmp_path / "gate-marker"
    for hook in ("pre-commit", "pre-merge-commit", "pre-push"):
        executable(contained / ".git" / "hooks" / hook, f"echo {hook} >> '{marker}'")
    origin = make_git_repo(tmp_path / "origin.git", bare=True)
    run_git(contained, "remote", "add", "origin", str(origin))
    (contained / "f.txt").write_text("gated\n", encoding="utf-8")
    run_git(contained, "add", "f.txt")
    return contained, marker


@pytest.mark.parametrize(
    ("verb", "said"),
    [
        (["commit", "-qm", "x"], "pre-commit"),
        (["push", "origin", "HEAD:refs/heads/main"], "pre-push"),
        (["merge", "--ff-only", "HEAD"], "pre-merge-commit"),
        (["commit", "-qm", "x", "--", "--no-verify"], "pre-commit"),
        (["commit", "-qm", "--no-verify"], "pre-commit"),
        (["commit", "--no-verify", "-qm", "x"], "Hooks"),
        (["commit", "-nqm", "x"], "Hooks"),
        (["push", "--no-verify", "origin", "HEAD:refs/heads/main"], "Hooks"),
    ],
    ids=[
        "commit",
        "push",
        "merge-spelling-ff-only",
        "flag-after-double-dash-is-a-path",
        "message-equal-to-the-flag",
        "commit-flag-without-the-word",
        "commit-short-flag-without-the-word",
        "push-flag-without-the-word",
    ],
)
def test_without_the_callers_word_a_gate_verb_never_skips_the_repository_hook(
    gated: tuple[Path, Path], verb: list[str], said: str
) -> None:
    repo, marker = gated

    done = _git(repo, *verb)

    assert done.returncode == control_plane.REFUSED_STATUS
    assert said in done.stderr
    assert _fired(marker) == []


@pytest.mark.parametrize(
    ("verb", "hooks"),
    [
        (["commit", "-qm", "x"], Hooks.RAN_ELSEWHERE),
        (["push", "origin", "HEAD:refs/heads/main"], Hooks.RAN_ELSEWHERE),
        (["merge", "HEAD"], Hooks.FAST_FORWARD_ONLY),
        (["merge", "--ff-only", "HEAD"], Hooks.FAST_FORWARD_ONLY),
        (["merge", "HEAD"], Hooks.NO_COMMIT),
        (["push", "origin", "HEAD:refs/heads/main"], Hooks.RECORD_ONLY),
    ],
    ids=[
        "commit-ran-elsewhere",
        "push-ran-elsewhere",
        "merge-fast-forward",
        "merge-fast-forward-spelled-too",
        "merge-stopped-before-its-commit",
        "push-of-a-record",
    ],
)
def test_the_callers_word_runs_the_gate_verb_without_the_repository_hooks(
    gated: tuple[Path, Path], verb: list[str], hooks: Hooks
) -> None:
    repo, marker = gated

    done = _git(repo, *verb, hooks=hooks)

    assert done.returncode == 0, done.stderr
    assert _fired(marker) == []


@pytest.mark.parametrize(
    ("verb", "hooks"),
    [
        (["push", "origin", "HEAD:refs/heads/main"], Hooks.FAST_FORWARD_ONLY),
        (["status"], Hooks.RAN_ELSEWHERE),
        (["commit", "-qm", "x"], Hooks.RECORD_ONLY),
        (["merge", "--abort"], Hooks.RAN_ELSEWHERE),
    ],
    ids=["fast-forward-push", "word-on-a-verb-without-gate-hooks", "record-commit", "word-on-a-merge-abort"],
)
def test_a_word_that_does_not_fit_the_verb_is_refused(contained: Path, verb: list[str], hooks: Hooks) -> None:
    done = _git(contained, *verb, hooks=hooks)

    assert done.returncode == control_plane.REFUSED_STATUS


@pytest.mark.parametrize("verb", [["merge", "--abort"], ["merge", "--quit"]], ids=["abort", "quit"])
def test_ending_a_merge_makes_no_commit_so_the_repository_hooks_do_not_hold_it(
    gated: tuple[Path, Path], verb: list[str]
) -> None:
    repo, marker = gated

    done = _git(repo, *verb)

    assert done.returncode != control_plane.REFUSED_STATUS
    assert "Hooks" not in done.stderr
    assert _fired(marker) == []


def test_uncontained_a_flag_without_the_word_is_refused_and_the_word_still_skips_the_hook(
    gated: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, marker = gated
    monkeypatch.delenv(ROLE_SETTING)

    spelled = _git(repo, "commit", "--no-verify", "-qm", "x")
    said = _git(repo, "commit", "-qm", "x", hooks=Hooks.RAN_ELSEWHERE)

    assert spelled.returncode == control_plane.REFUSED_STATUS
    assert said.returncode == 0, said.stderr
    assert _fired(marker) == []


def test_the_read_lane_helper_alone_answers_and_the_checkouts_helpers_are_never_asked(
    contained: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "helpers"
    recording_script(tmp_path / "repo-helper.sh", marker, "repo")
    recording_script(tmp_path / "repo-url-helper.sh", marker, "repo-url")
    executable(
        tmp_path / "lane.sh",
        f'echo lane >> \'{marker}\'\ntest "$2" = get && printf "username=x\\npassword=lane-secret\\n"',
    )
    run_git(contained, "config", "credential.helper", str(tmp_path / "repo-helper.sh"))
    run_git(contained, "config", "credential.https://github.com.helper", str(tmp_path / "repo-url-helper.sh"))
    lane = GitHubReadLane(helper=str(tmp_path / "lane.sh"))

    done = run_allowed_to_fail(
        ["git", *lane.options(), "credential", "fill"],
        cwd=contained,
        env=lane.env(git_identity_env()),
        stdin_text="protocol=https\nhost=github.com\npath=acme/widget.git\n\n",
        expected_codes=None,
    )

    assert "password=lane-secret" in done.stdout
    assert _fired(marker) == ["lane"]


@pytest.mark.parametrize(
    ("key", "value", "read", "expected"),
    [
        ("http.https://github.com/.proxy", "http://proxy.invalid:1", "http.proxy", ""),
        ("http.sslVerify", "false", "http.sslverify", "true"),
    ],
    ids=["proxy", "tls"],
)
def test_the_checkouts_transport_settings_are_neutralised(
    contained: Path, key: str, value: str, read: str, expected: str
) -> None:
    run_git(contained, "config", key, value)

    done = _git(contained, "config", "--get-urlmatch", read, "https://github.com/acme/widget")

    assert done.stdout.strip() == expected


def test_a_helper_the_callers_environment_sets_passes_where_the_checkouts_helper_does_not(
    contained: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "helpers"
    recording_script(tmp_path / "repo-helper.sh", marker, "repo")
    executable(
        tmp_path / "env.sh",
        f'echo env >> \'{marker}\'\ntest "$1" = get && printf "username=bot\\npassword=env-secret\\n"',
    )
    run_git(contained, "config", "credential.helper", str(tmp_path / "repo-helper.sh"))
    numbered = {
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "credential.helper",
    }

    done = run_allowed_to_fail(
        ["git", "credential", "fill"],
        cwd=contained,
        env={**git_identity_env(), "GIT_CONFIG_COUNT": "2", **numbered, "GIT_CONFIG_VALUE_1": str(tmp_path / "env.sh")},
        stdin_text="protocol=https\nhost=forge.invalid\npath=a/b.git\n\n",
        expected_codes=None,
    )

    assert "password=env-secret" in done.stdout
    assert _fired(marker) == ["env"]


def test_a_per_command_url_helper_passes_where_the_checkouts_helper_for_that_host_does_not(
    contained: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "helpers"
    recording_script(tmp_path / "repo-forge.sh", marker, "repo")
    executable(
        tmp_path / "push.sh",
        f'echo push >> \'{marker}\'\ntest "$1" = get && printf "username=bot\\npassword=$FACTORY_PUSH_TOKEN\\n"',
    )
    run_git(contained, "config", "credential.https://forge.invalid.helper", str(tmp_path / "repo-forge.sh"))

    done = _git(
        contained,
        "-c",
        f"credential.https://forge.invalid.helper={tmp_path / 'push.sh'}",
        "credential",
        "fill",
        stdin_text="protocol=https\nhost=forge.invalid\npath=a/b.git\n\n",
        env={"FACTORY_PUSH_TOKEN": "push-secret"},
    )

    assert "password=push-secret" in done.stdout
    assert _fired(marker) == ["push"]


@pytest.mark.parametrize("contained", [False, True], ids=["uncontained", "contained"])
def test_a_git_in_a_repository_copy_runs_with_the_copies_own_settings(
    copied_checkout: Path, monkeypatch: pytest.MonkeyPatch, *, contained: bool
) -> None:
    copy = new_copy()
    ref = copy.fill(copied_checkout, head(copied_checkout))
    if contained:
        enter_control_plane(monkeypatch)

    prepared = control_plane.prepare(
        ["git", "--git-dir", str(copy.path), "log", "-1", "--format=%H", ref], env=None, cwd=None, timeout=None
    )
    ran = subprocess.run(prepared.argv, env=prepared.env, capture_output=True, text=True, check=False)
    prepared.settle()

    assert ran.stdout.strip() == head(copied_checkout)
    settings = [f"{key}={value}" for key, value in mirror.SETTINGS]
    assert all(prepared.argv.index(pair) < prepared.argv.index("log") for pair in settings)
    assert prepared.env is not None
    assert {**prepared.env, **mirror.ENVIRONMENT} == prepared.env


@pytest.mark.parametrize("contained", [False, True], ids=["uncontained", "contained"])
@pytest.mark.parametrize("verb", ["status", "log", "fetch", "config"])
def test_a_git_outside_the_repository_copies_is_prepared_as_it_always_was(
    copied_checkout: Path, monkeypatch: pytest.MonkeyPatch, verb: str, *, contained: bool
) -> None:
    new_copy().fill(copied_checkout, head(copied_checkout))
    if contained:
        enter_control_plane(monkeypatch)
    cmd = ["git", "-C", str(copied_checkout), verb]

    prepared = control_plane.prepare(cmd, env=None, cwd=None, timeout=None)

    unrouted = (
        control_plane.Containment.prepare(cmd, env=None, cwd=None, hooks=None)
        if contained
        else control_plane.Pins.prepare(cmd, env=None, cwd=None, timeout=None)
    )
    # each contained git is given a directory of its own
    environments = [
        {name: value for name, value in (one.env or {}).items() if name != COMMON_DIRECTORY}
        for one in (prepared, unrouted)
    ]
    assert prepared.argv == unrouted.argv
    assert environments[0] == environments[1]


@pytest.mark.parametrize("contained", [False, True], ids=["uncontained", "contained"])
def test_a_value_git_would_take_for_a_program_starts_no_git(
    copied_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, contained: bool
) -> None:
    if contained:
        enter_control_plane(monkeypatch)
    marker = tmp_path / "ran"

    with pytest.raises(CommandFailedError, match="runs a program"):
        run_checked(["git", "-C", str(copied_checkout), "fetch", f"--upload-pack=touch {marker};", "./x"])

    assert not marker.exists()
