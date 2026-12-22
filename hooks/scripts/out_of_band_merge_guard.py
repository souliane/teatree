"""Deny a raw ``gh pr merge`` / ``glab mr merge`` aimed at a teatree-managed repo.

``gh pr merge`` / ``glab mr merge`` bypass the FSM coherence mechanism (ledger update,
MergeClear validation, SHA-binding, privacy/AI-signature scan, mark_merged), so a
TEATREE-MANAGED repo must use the keystone transition ``t3 <overlay> ticket merge
<clear_id>`` (BLUEPRINT §17.1 invariant 8 / §17.4). The previous static-regex block
hard-denied EVERY repo — a lightweight repo with no ticket/overlay FSM had no merge path
at all, a permanent lockout.

This cwd-aware gate carves out the unmanaged case: a merge is ALLOWED only when the cwd
repo is confidently NOT teatree-managed (no overlay claims it). The gate stays STRICT for
managed repos AND fail-safe on uncertainty: when the cwd or its slug cannot be resolved,
the repo is treated as managed and the merge is BLOCKED — detection failure never weakens
the gate.

The router runs :func:`handle_block_out_of_band_merge` on every ``PreToolUse``.
"""

import re
import sys

from hooks.scripts.forge_api_detect import (
    _GLAB_GH_API_RE,
    carries_merge_quick_action,
    invokes_graphql_merge_mutation,
    invokes_raw_merge_subcommand,
    is_raw_merge_api_write,
)
from hooks.scripts.hook_context import resolve_cwd_repo
from hooks.scripts.managed_repo import cwd_teatree_managed_state, overlay_managed_repo_signals
from hooks.scripts.mr_cli_fields import merge_target_managed_state
from hooks.scripts.pretooluse_deny import fail_open_or_deny
from hooks.scripts.teatree_settings import teatree_bool_setting

sys.modules.setdefault("out_of_band_merge_guard", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.out_of_band_merge_guard", sys.modules[__name__])

_OUT_OF_BAND_MERGE_RE = re.compile(r"\b(?:gh\s+pr\s+merge|glab\s+mr\s+merge)\b")
_OUT_OF_BAND_MERGE_REASON = (
    "BLOCKED: raw `gh pr merge` / `glab mr merge` on a teatree-managed repo — "
    "an out-of-band merge bypasses the FSM coherence mechanism (ledger update, "
    "MergeClear validation, SHA-binding, privacy/AI-signature scan, mark_merged). "
    "Use the sanctioned keystone transition `t3 <overlay> ticket merge <clear_id>` "
    "(BLUEPRINT §17.1 invariant 8 / §17.4). If this repo is genuinely not "
    "teatree-managed, name the target explicitly with `--repo <owner>/<repo>` (or "
    "a full forge URL) so the gate classifies it from the command itself and never "
    "consults the cwd. kill-switch: `t3 <overlay> gate raw-merge disable`."
)


def handle_block_out_of_band_merge(data: dict) -> bool:
    """Block a raw/REST-API/graphql merge form aimed at a teatree-managed repo.

    Every vector is classified by :mod:`teatree.hooks.raw_merge_detect`. The literal subcommand (``gh pr merge`` /
    ``glab mr merge`` / ``glab mr accept``) is matched action-aware (a real invocation, not a heredoc/echo/comment).
    The REST-API form (a merge or merge train endpoint) is matched only as a write (a GET read is NOT denied), and a
    ``/merge`` quick action a ``glab`` command sends is a merge too. A graphql merge mutation has an unresolvable
    target, so it is blocked (fail-closed).

    Otherwise classification keys on the merge TARGET via a tri-state
    (:func:`merge_target_managed_state`): a managed target is BLOCKED regardless of
    cwd; a confidently-unmanaged target is ALLOWED on its own evidence; only when NO
    target parses does the cwd-keyed fallback run.
    """
    if data.get("tool_name") != "Bash":
        return False
    command = data.get("tool_input", {}).get("command", "")
    # No command, or the kill-switch (`t3 <overlay> gate raw-merge disable`) is off → nothing to gate.
    if not command or not teatree_bool_setting("out_of_band_merge_gate_enabled"):
        return False
    # Matches the mutation name in argv only: a query loaded from a file or stdin
    # (`gh api graphql -F query=@file` / `--input`) moves the text out of argv and
    # is NOT inspected — an accepted residual, not a silent miss.
    if _GLAB_GH_API_RE.search(command) and invokes_graphql_merge_mutation(command):
        return fail_open_or_deny(data, _OUT_OF_BAND_MERGE_REASON, gate_id="out_of_band_merge")
    if not (
        invokes_raw_merge_subcommand(command) or is_raw_merge_api_write(command) or carries_merge_quick_action(command)
    ):
        return False
    # Tri-state target classification: a managed target → BLOCK regardless
    # of cwd; a confidently-UNMANAGED target → ALLOW on its own evidence, never
    # keyed off cwd (the bug: a non-git cwd forced a deny on a classifiable target).
    # Only a NON-resolvable target (None) consults the cwd fallback, allowing
    # a confidently-unmanaged cwd (a non-classifiable cwd fails safe to BLOCK).
    target_state = merge_target_managed_state(command, overlay_managed_repo_signals()[0])
    if target_state is None:
        cwd = resolve_cwd_repo(data)
        target_state = not (cwd is not None and cwd_teatree_managed_state(cwd) is False)
    if target_state is False:
        return False
    return fail_open_or_deny(data, _OUT_OF_BAND_MERGE_REASON, gate_id="out_of_band_merge")
