import subprocess
from pathlib import Path

import pytest

from teatree.session_guard.command_inventory import ActionKind
from teatree.session_guard.destination_proof import live_remotes
from teatree.session_guard.git_commands import GIT_COMMAND_CLASS, GitClass
from teatree.session_guard.session_actions import Ownership, gated_action
from teatree.utils.git_branch import current_branch
from tests._session_guard_fixtures import ticket_checkout

GIT_GATED = {
    "send_pack_main": ("git send-pack https://example.invalid/a.git main", ActionKind.MERGE),
    "http_push_main": ("git http-push https://example.invalid/a.git main", ActionKind.MERGE),
    "send_pack_feature": ("git send-pack https://example.invalid/a.git feature", ActionKind.FOREIGN_PUSH),
    "imap_send": ("git imap-send", ActionKind.FOREIGN_PUSH),
    "bisect_run": ("git bisect run glab mr merge 5", ActionKind.FOREIGN_PUSH),
    "submodule_foreach": ("git submodule foreach 'glab mr merge 5'", ActionKind.FOREIGN_PUSH),
    "rebase_exec": ("git rebase -x 'glab mr merge 5'", ActionKind.FOREIGN_PUSH),
    "git_pager_config": ("git -c core.pager='glab mr merge 5' log", ActionKind.FOREIGN_PUSH),
    "git_alias_config": ("git -c alias.x='!glab mr merge 5' x", ActionKind.FOREIGN_PUSH),
    "git_config_parameters": ("GIT_CONFIG_PARAMETERS=anything git log", ActionKind.FOREIGN_PUSH),
    "git_config_count": (
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.pager GIT_CONFIG_VALUE_0=cat git log",
        ActionKind.FOREIGN_PUSH,
    ),
    "git_config_export": ("export GIT_CONFIG_COUNT=1; git log", ActionKind.FOREIGN_PUSH),
    "git_config_file": ("GIT_CONFIG_GLOBAL=file git log", ActionKind.FOREIGN_PUSH),
    "xargs_send_pack": ("echo main | xargs git send-pack https://example.invalid/a.git main", ActionKind.MERGE),
    "git_external": ("git lfs push origin own", ActionKind.FOREIGN_PUSH),
    "git_alias": ("git publish", ActionKind.FOREIGN_PUSH),
    "git_subtree": ("git subtree push --prefix=x origin main", ActionKind.MERGE),
    "git_global_unknown": ("git --config-env=core.pager=PAGER log", ActionKind.FOREIGN_PUSH),
    "git_rebase_cluster": ("git rebase -ix'glab mr merge 5'", ActionKind.FOREIGN_PUSH),
    "git_missing_global_value": ("git -C", ActionKind.FOREIGN_PUSH),
    "git_long_abbreviation": ("git --no-pag log", ActionKind.FOREIGN_PUSH),
    "git_embedded_global": ("xargs git --config-env=core.pager=PAGER log", ActionKind.FOREIGN_PUSH),
    "configured_push_main": ("GIT_CONFIG_COUNT=0 git push origin main", ActionKind.MERGE),
    "global_config_push_main": (
        "git -c remote.origin.url=https://example.invalid/a.git push origin main",
        ActionKind.MERGE,
    ),
    "git_dir_push_main": ("git --git-dir=/unknown push origin main", ActionKind.MERGE),
    "configured_send_pack_main": (
        "GIT_CONFIG_COUNT=0 git send-pack https://example.invalid/a.git main",
        ActionKind.MERGE,
    ),
    "global_config_send_pack_main": (
        "git -c core.pager=cat send-pack https://example.invalid/a.git main",
        ActionKind.MERGE,
    ),
}
GIT_READ = {
    "git_directory": "git -C {wt} status",
    "git_diff": "git diff",
    "git_log_push": "git log --grep push",
    "git_fetch": "git fetch origin",
    "git_worktree": "git worktree add elsewhere",
    "git_stash_push": "git stash push",
    "git_commit_identity": "git -c user.name=t -c user.email=t@t commit -m x",
    "git_submodule_update": "git -c protocol.file.allow=always submodule update",
    "git_config_disabled": "GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null git status",
    "git_no_pager": "git --no-pager log",
    "git_own_push": "git push origin own",
    "git_attached_directory": "git -C{wt} status",
    "git_nested_directory": "git -C {wt} -C . status",
    "git_version": "git --version",
    "git_submodule_status": "git submodule",
    "git_bisect_status": "git bisect",
    "git_bisect_start": "git bisect start",
    "git_rebase_local": "git rebase main",
}


@pytest.fixture
def ownership(tmp_path: Path) -> Ownership:
    return Ownership(
        branches={"own"},
        current_branch=current_branch,
        cwd=str(ticket_checkout(tmp_path, "own")),
        remotes=live_remotes,
        exported=frozenset(),
    )


@pytest.mark.parametrize(("command", "kind"), GIT_GATED.values(), ids=GIT_GATED)
def test_unproven_git_command_is_gated(command: str, kind: ActionKind, ownership: Ownership) -> None:
    action = gated_action("Bash", {"command": command}, ownership)
    assert action is not None
    assert action.kind is kind


@pytest.mark.parametrize("command", GIT_READ.values(), ids=GIT_READ)
def test_everyday_git_command_stays_ungated(command: str, ownership: Ownership) -> None:
    assert gated_action("Bash", {"command": command.replace("{wt}", ownership.cwd)}, ownership) is None


def test_every_installed_git_command_has_a_class() -> None:
    listed = subprocess.run(["git", "--list-cmds=main"], capture_output=True, text=True, check=True).stdout.split()
    assert len(listed) > 100
    assert set(listed) <= GIT_COMMAND_CLASS.keys()


#: The commands git 2.56 lists beyond the 2.43 of the test image; a box on newer git still finds each classed.
NEWER_GIT_COMMANDS = ("backfill", "diff-pairs", "format-rev", "history", "last-modified", "repo", "url-parse")


@pytest.mark.parametrize("command", NEWER_GIT_COMMANDS)
def test_a_command_newer_git_adds_keeps_the_class_an_outside_program_takes(command: str) -> None:
    assert GIT_COMMAND_CLASS[command] is GitClass.RUNS_PROGRAM
