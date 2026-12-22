"""PreCompact: write down, from durable state alone, what a compacted session needs to go on.

``session_start_bootstrap`` reads it back at the ``SessionStart`` that follows a compaction.
"""

import contextlib
from pathlib import Path

from hooks.scripts import state_files
from hooks.scripts.hook_context import resolve_cwd_repo
from hooks.scripts.loop_registry_path import read_loop_registry
from hooks.scripts.state_files import ensure_state_dir, read_lines, state_file
from hooks.scripts.stop_snapshot_slot import open_prs_for_repo, render_git_state_section, run_prepare_stop_best_effort

T3_TEMP_PREFIX = "t3-snapshot-"


def _render_open_prs_section(repo: Path) -> list[str]:
    try:
        prs = open_prs_for_repo(repo)
    except Exception:  # noqa: BLE001 — never block compaction on a lookup
        return []
    if not prs:
        return []
    lines = ["", "## Open PRs (this repo, @me, open)"]
    for pr in prs:
        number = pr.get("number", "?")
        title = pr.get("title", "(no title)")
        head = pr.get("headRefName", "")
        draft = " [draft]" if pr.get("isDraft") else ""
        suffix = f" — `{head}`" if head else ""
        lines.append(f"- #{number}{draft}: {title}{suffix}")
    return lines


def _render_no_commit_section(session_id: str) -> list[str]:
    """Surface sub-agents that terminated without committing.

    Reads the ``<session>.no-commit`` signals recorded by
    :func:`handle_subagent_stop_no_commit` so the post-compaction recovery
    snapshot tells the main agent NOT to assume the lost work landed.
    """
    no_commit = read_lines(state_file(session_id, "no-commit"))
    if not no_commit:
        return []
    lines = [
        "",
        "## Sub-agents that terminated WITHOUT committing",
        (
            "These sub-agents ended on a work branch with 0 commits — their "
            "edits are lost on worktree teardown. Do NOT assume the work "
            "landed; re-dispatch each and require a commit before finishing."
        ),
    ]
    for line in no_commit:
        branch, _, worktree = line.partition("\t")
        lines.append(f"- branch `{branch}` at `{worktree}` — nothing committed")
    return lines


def _durable_session_snapshot(session_id: str, data: dict | None = None) -> str:
    """Build a recovery snapshot for *session_id* from DURABLE state only.

    A background sub-agent (a per-unit loop sub-agent,
    reviewer, task agent) auto-compacts without ever running
    ``/t3:retro``, so the behavioral "agent writes its own snapshot" path
    never fires for it. Reconstruct "who am I / what am I doing / where"
    purely from state that already outlives the transcript: whether this
    session is the loop-tick owner (a single Django-free
    ``OWNER_LOOP`` record; there is no roster of singletons and no spawn
    brief) and the per-session active-repos / loaded-skills tracking
    files. No reliance on the agent having done anything.

    The original capture was too thin to actually resume —
    just the ever-touched ``.active`` ledger and the loaded skills. This
    additionally pins, when ``data`` carries the harness ``cwd``: the
    current worktree, branch, HEAD short SHA, uncommitted/unpushed counts, the live open PRs
    for that repo (best-effort, never blocking) and the to-do list (:func:`read_harness_todos`).
    """
    data = data or {}
    lines = [
        f"# Auto-recovery snapshot — session `{session_id}`",
        "",
        (
            "Written by the PreCompact hook from durable state (no retro required). "
            "Use this to re-derive your identity and assignment after compaction."
        ),
    ]

    cwd_repo = resolve_cwd_repo(data)
    if cwd_repo is not None:
        lines += ["", "## Current working directory", f"- `{cwd_repo}`"]
        lines += render_git_state_section(cwd_repo)
        lines += _render_open_prs_section(cwd_repo)

    owned = [
        (name, entry)
        for name, entry in read_loop_registry().items()
        if isinstance(entry, dict) and entry.get("session_id") == session_id
    ]
    if owned:
        lines += [
            "",
            "## Loop assignment",
            (
                "This session holds the host's attended loop slot. "
                "The `t3 worker` runs the loops; there is nothing to re-arm."
            ),
        ]
        for _name, entry in sorted(owned):
            agent_id = entry.get("agent_id") or "(agent id not recorded)"
            lines.append(f"- tick-owner agentId `{agent_id}` (pid {entry.get('pid', '?')})")

    dispatched = read_lines(state_file(session_id, "agents"))
    if dispatched:
        lines += [
            "",
            "## Dispatched background sub-agents",
            (
                "Ad-hoc `Agent`-tool sub-agents dispatched this session. "
                "Their agentIds are the handle `SendMessage` needs "
                "to resume / steer / collect a still-running agent — reuse "
                "them rather than re-dispatching duplicate work."
            ),
        ]
        for line in dispatched:
            agent_id, _, role = line.partition("\t")
            lines.append(f"- agentId `{agent_id}` — {role or '(no description)'}")

    lines += _render_no_commit_section(session_id)

    from teatree.core.harness_todos import read_harness_todos

    todos = read_harness_todos(session_id)
    if todos:
        lines += ["", "## Pending TODOs", *(f"- [{status}] {content}" for status, content in todos)]

    active = read_lines(state_file(session_id, "active"))
    if active:
        lines += ["", "## Repos touched this session", *(f"- {repo}" for repo in active)]

    skills = read_lines(state_file(session_id, "skills"))
    if skills:
        lines += ["", "## Skills loaded this session", f"- {', '.join(skills)}"]

    return "\n".join(lines) + "\n"


def _write_precompact_snapshot(session_id: str, data: dict | None = None) -> None:
    """Persist the durable-state snapshot under the recovery-recognized name.

    Reuses the ``t3-snapshot-`` prefix that :func:`_find_temp_files`
    (called by the SessionStart/compact recovery path) already
    scans, keyed by session id with a fixed ``-precompact``
    suffix so a single deterministic file is overwritten each compaction
    (not an ever-growing pile). Best-effort: a snapshot write must never
    block compaction.
    """
    if not session_id:
        return
    target = state_files.STATE_DIR / f"{T3_TEMP_PREFIX}{session_id}-precompact.md"
    # ``ensure_state_dir`` (a ``mkdir``) is the more likely OSError source
    # than the write itself (read-only fs / parent perms) — both must be
    # suppressed so the docstring's "must never block compaction" holds.
    with contextlib.suppress(OSError):
        ensure_state_dir()
        target.write_text(_durable_session_snapshot(session_id, data), encoding="utf-8")


def handle_pre_compact(data: dict) -> None:
    """Snapshot durable state for the post-compaction ``SessionStart`` to recover — and write nothing to stdout.

    The snapshot is unconditional and behavior-independent, so a
    background sub-agent with no lifecycle skill recovers too. The harness appends
    a PreCompact hook's stdout to the summarizer's compaction instructions, so
    anything printed here would steer the summary rather than reach the agent.

    Note: *when* auto-compaction fires is governed by the
    harness env var ``CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`` (not a teatree
    setting); tune it at the harness-settings layer, not in teatree code.
    """
    session_id = data.get("session_id", "")
    if not session_id:
        return

    _write_precompact_snapshot(session_id, data)
    run_prepare_stop_best_effort(session_id, data)
