"""A verbatim quote of the user stays out of public posts, dispatch prompts and new task entries.

The publish and the dispatch arm refuse the call (``PreToolUse``). The task-entry arm (``TaskCreated``) only warns: a
block there would delete the task the tool already stored.
"""

import contextlib
import json
import sys

from hooks.scripts.hook_context import resolve_cwd_repo
from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.pretooluse_deny import emit_pretooluse_deny
from hooks.scripts.quote_scanner_verdict_io import quote_scanner_high_block_message
from hooks.scripts.quote_verdict import resolve_high_verdict


def handle_quote_scanner_pretool(data: dict) -> bool:
    """Refuse a publish whose body carries a verbatim user-quote pattern.

    Enforces "never quote the user verbatim in public text" before publish.
    Surfaces covered include Bash calls
    that publish to GitHub/GitLab/Slack/git itself (``gh issue create``,
    ``glab mr update``, ``git commit -m``, ``curl … chat.postMessage``
    and siblings), the per-overlay t3 publish family (``review
    post-comment``, ``notify send``,
    ``ticket create-issue``, ``t3 slack react``), and the Slack MCP
    ``send_message`` tools.

    HIGH match ⇒ refuse via ``permissionDecision: deny`` + a reason that
    names the matched patterns and directs a false match to the owner, who may
    approve a per-call override. MEDIUM-only ⇒ stderr warning, publish
    proceeds. Every decision (including overrides) lands in the
    quote-scanner JSONL ledger so cold review can audit what the gate
    saw.

    An unreadable shell command gets a deny verdict. The outer handler reports other
    internal failures on stderr so a missing scanner can be diagnosed.

    The Slack-MCP arm is reached via the ``mcp__.*[Ss]lack.*`` matcher.
    """
    try:
        with teatree_src_on_path():
            return _run_quote_scanner_pretool(data)
    except Exception as exc:  # noqa: BLE001 — crash-proof hook: any failure degrades, never breaks the tool call
        # Fail OPEN on any internal error (a crashing hook is worse than no
        # scan), but NOT silently: an unscanned body on the PUBLIC-egress publish
        # path is exactly the leak this gate exists to catch, so name the failure
        # loudly on stderr. A failed
        # stderr write must itself never break the tool call.
        with contextlib.suppress(OSError):
            sys.stderr.write(
                "[teatree] NOTE: pre-publish quote-scanner gate failed open on an internal error "
                f"({type(exc).__name__}: {exc}); the publish body was NOT scanned for verbatim user quotes. "
                "This is a fail-open safeguard (a crashing hook is worse than no scan), NOT a clean scan — "
                "fix the underlying error, or verify the body by hand before it reaches a public surface.\n"
            )
        return False


def _run_quote_scanner_pretool(data: dict) -> bool:
    """Run the quote scan after the hook has added the checkout to the import path."""
    from typing import cast

    from teatree.hooks import quote_gate_messages, quote_scanner, shell_tokens

    tool_name = data.get("tool_name", "")
    raw_input = data.get("tool_input", {}) or {}
    if not isinstance(raw_input, dict):
        return False
    tool_input = cast("quote_scanner.ToolInput", raw_input)

    try:
        payload = quote_scanner.extract_publish_payload(tool_name, tool_input, resolve_cwd_repo(data))
        if payload is None:
            return False

        result = quote_scanner.scan_text(payload)
        if result.has_high:
            command = tool_input.get("command", "")
            verdict = resolve_high_verdict(command, resolve_cwd_repo(data))
            block_message = quote_scanner_high_block_message(
                quote_scanner, quote_gate_messages, tool_name, result, verdict
            )
            return emit_pretooluse_deny(block_message, gate_id="quote_scanner") if block_message is not None else False
    except shell_tokens.ShellWordError as exc:
        return emit_pretooluse_deny(exc.refusal, gate_id="quote_scanner")

    if result.has_medium:
        sys.stderr.write(quote_gate_messages.format_warn_message(result) + "\n")
        quote_scanner.log_decision(
            tool_name=tool_name,
            decision="warn",
            result=result,
            override=False,
        )
        return False

    quote_scanner.log_decision(
        tool_name=tool_name,
        decision="allow",
        result=result,
        override=False,
    )
    return False


def handle_dispatch_prompt_quote_scanner(data: dict) -> bool:
    """Refuse an ``Agent``/``Task`` dispatch whose prompt carries verbatim user-voice/PII.

    Companion to the publish-boundary gate
    (:func:`handle_quote_scanner_pretool`). The publish gate fires too late
    to stop a leak that travels through dispatch: the main agent pastes a
    verbatim user quote into a sub-agent brief as "context", the sub-agent
    loads it into model context, and faithfully echoes it into a later
    published MR/issue/note — by which point the verbatim is already in
    play. This gate closes that boundary: it scans the dispatch prompt
    BEFORE the sub-agent is spawned.

    REUSES the existing ``quote_scanner.scan_text`` detector (no second
    matcher). Only a HIGH-confidence match denies — MEDIUM attribution
    shapes pass silently, because the fleet dispatches constantly and a
    false-deny on an ordinary brief is costlier here than a warn. The
    privacy gate accepts no inline escape; a HIGH match always denies.

    Fail-open on any internal error (a crashing gate is worse than no
    scan): the ``sys.path`` bootstrap + exception swallow mirror the
    posture of the publish gate. Every decision lands in the shared
    quote-scanner ledger so cold review can audit what the gate saw.

    """
    try:
        with teatree_src_on_path():
            return _run_dispatch_quote_scanner(data)
    except Exception:  # noqa: BLE001 — crash-proof hook: any failure degrades silently, never breaks the tool call
        return False


def _run_dispatch_quote_scanner(data: dict) -> bool:
    """Dispatch quote-scanner inner body — assumes ``teatree`` is importable.

    Split out of :func:`handle_dispatch_prompt_quote_scanner` so the outer
    wrapper owns the ``sys.path`` bootstrap + fail-open handler without
    inflating its return count.
    """
    from typing import cast

    from teatree.hooks import quote_gate_messages, quote_scanner

    tool_name = data.get("tool_name", "")
    raw_input = data.get("tool_input", {}) or {}
    if not isinstance(raw_input, dict):
        return False
    tool_input = cast("quote_scanner.ToolInput", raw_input)

    payload = quote_scanner.extract_dispatch_payload(tool_name, tool_input)
    if payload is None:
        return False

    result = quote_scanner.scan_text(payload)

    if result.has_high:
        quote_scanner.log_decision(
            tool_name=f"{tool_name}:dispatch",
            decision="deny",
            result=result,
            override=False,
        )
        return emit_pretooluse_deny(
            quote_gate_messages.format_dispatch_block_message(result), gate_id="dispatch_quote_scanner"
        )

    # MEDIUM-only or clean: allow silently (no stderr warning on dispatch —
    # the fleet dispatches constantly; only HIGH is actionable here).
    quote_scanner.log_decision(
        tool_name=f"{tool_name}:dispatch",
        decision="allow",
        result=result,
        override=False,
    )
    return False


def handle_dispatch_prompt_quote_scanner_on_task_create(data: dict) -> bool:
    if not data.get("session_id"):
        return False

    try:
        with teatree_src_on_path():
            return _warn_on_task_entry_quote(data)
    except Exception:  # noqa: BLE001 — TaskCreated aborts even on a traceback written to stderr.
        return False


def _warn_on_task_entry_quote(data: dict) -> bool:
    from teatree.hooks import quote_gate_messages, quote_scanner

    subject = data.get("task_subject", "") or ""
    description = data.get("task_description", "") or ""
    result = quote_scanner.scan_text(f"{subject}\n{description}")
    quote_scanner.log_decision(
        tool_name="TaskCreated:quote",
        decision="warn" if result.has_high else "allow",
        result=result,
        override=False,
    )
    if not result.has_high:
        return False

    json.dump({"systemMessage": quote_gate_messages.format_task_entry_warning_message(result)}, sys.stdout)
    return True
