"""PreToolUse, gate 12: a pull request moves toward review only with its changed lines covered.

It fires where a request becomes reviewable: ``gh pr ready``, a create that is no draft, and the same through the
forge's API. A draft, ``gh pr ready --undo`` (the way back this gate asks for) and a commit do not. It refuses on a
measured finding only; a measurement that crashed, timed out or gave no verdict passes with a note.
"""

from hooks.scripts.coverage_gate import coverage_finding_for_command, is_merge_class_command
from hooks.scripts.pretooluse_deny import fail_open_or_deny


def _is_merge_class_mutation(data: dict) -> bool:
    """Whether this tool call moves a PR toward review/merge.

    ``gh pr ready`` (un-drafting) or a non-draft ``gh pr create`` /
    ``glab mr create`` or a ``gh api``/``glab api`` POST to a PR/MR
    collection endpoint (same semantic effect, same gate). ``gh pr ready --undo`` (return-to-draft, the gate's own
    remediation) and ``--draft`` creation are excluded. The verb detection
    (:func:`coverage_gate.is_merge_class_command`) runs on the quote/heredoc-
    stripped skeleton, so a mere MENTION inside a quoted argument or heredoc
    body never fires the gate.
    """
    return data.get("tool_name") == "Bash" and is_merge_class_command(data.get("tool_input", {}).get("command", ""))


def handle_block_uncovered_diff(data: dict) -> bool:
    """Refuse a PR un-draft or non-draft create when Gate 12 returns a negative verdict."""
    if not _is_merge_class_mutation(data):
        return False
    finding = coverage_finding_for_command(data.get("tool_input", {}).get("command", ""), data.get("cwd"))
    if finding is None:
        return False
    return fail_open_or_deny(
        data,
        "BLOCKED by gate 12 (BLUEPRINT §17.6.3).\n" + finding,
        gate_id="diff_coverage",
    )
