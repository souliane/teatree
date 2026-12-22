"""Deny ``git reset --hard`` and a deleting ``git clean`` in any checkout.

The detection lives in the ``teatree.hooks.whole_tree_discard_detect`` leaf, registered in the shared
hard-deny registry so Lane B refuses the same command. The deny goes through
``fail_open_or_deny``, so an audited ``[gate-escape:whole_tree_discard: <reason>]`` token, the
self-rescue allowlist and the circuit breaker keep it from locking a session out. A detection that
fails refuses the command, since nothing then shows it discards nothing. Cold-import safe: stdlib
plus the ``managed_repo`` sibling at module top.
"""

import logging
import sys

from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.pretooluse_deny import fail_open_or_deny

sys.modules.setdefault("whole_tree_discard_guard", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.whole_tree_discard_guard", sys.modules[__name__])
logger = logging.getLogger(__name__)

_UNREAD_REASON = (
    "BLOCKED: the whole-tree discard guard could not read this command ({cause}), so it cannot rule out "
    "`git reset --hard` or a `git clean` that deletes. Run it again; if it keeps failing, the guard needs a fix."
)


def handle_block_whole_tree_discard(data: dict) -> bool:
    if data.get("tool_name") != "Bash":
        return False
    command = data.get("tool_input", {}).get("command", "")
    if not command:
        return False
    try:
        with teatree_src_on_path():
            from teatree.hooks import git_alias, whole_tree_discard_detect

            reader = git_alias.alias_reader(str(data.get("cwd") or ""))
            reason = whole_tree_discard_detect.whole_tree_discard_deny_reason(command, alias=reader)
    except Exception as exc:
        logger.warning("whole-tree discard detection failed; the command is refused", exc_info=True)
        reason = _UNREAD_REASON.format(cause=type(exc).__name__)
    if reason is None:
        return False
    return fail_open_or_deny(data, reason, gate_id="whole_tree_discard")
