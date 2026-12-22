"""PreToolUse: no source edit on a protected branch of a managed repository."""

from pathlib import Path

from hooks.scripts.hook_context import FILE_PATH_TOOLS
from hooks.scripts.managed_repo import (
    file_is_inside_worktree,
    is_agent_state_path,
    load_protected_branches,
    repo_root_is_teatree_managed,
    resolve_branch_and_root,
)
from hooks.scripts.pretooluse_deny import fail_open_or_deny


def handle_protect_default_branch(data: dict) -> bool:
    """Block Edit/Write on a source file in a teatree-MANAGED protected-branch repo.

    Scoped to the TARGET FILE's own repo, never to the cwd's branch and
    never to "any git repo". The block fires only when ALL hold:

    1. the tool is ``Edit``/``Write`` with a ``file_path``;
    2. the path is NOT agent-harness state (memory / todos / per-project
        state) — those are git-tracked scratch state, never protected
        source, so they are exempt even on ``main``;
    3. the file's enclosing git repo is on a protected branch;
    4. the file genuinely lives inside that repo's working tree;
    5. that repo is teatree-MANAGED (core + the active overlay's
        registered repos) — an unmanaged repo on ``main`` (a dotfiles
        clone, an unrelated project) is NOT this gate's concern.

    Any condition unmet → allow (fail open). A git error, an
    unresolvable repo, or an unclassifiable slug all allow — the
    gate-over-deny class this change closes means uncertainty errs toward
    letting the write through, not blocking it.
    """
    tool_name = data.get("tool_name", "")
    file_path = data.get("tool_input", {}).get("file_path", "")
    # Agent-harness state is never repo source — allow it even on `main`.
    if tool_name not in FILE_PATH_TOOLS or not file_path or is_agent_state_path(file_path):
        return False

    resolved = resolve_branch_and_root(str(Path(file_path).parent))
    if resolved is None:
        return False
    branch, repo_root = resolved

    if (
        branch not in load_protected_branches()
        or not file_is_inside_worktree(repo_root, file_path)
        or not repo_root_is_teatree_managed(repo_root)
    ):
        return False

    return fail_open_or_deny(
        data,
        f"BLOCKED: file is on protected branch '{branch}' in a teatree-managed repo. "
        "Create a worktree first with `t3 <overlay> workspace ticket`.",
        gate_id="protect_default_branch",
    )
