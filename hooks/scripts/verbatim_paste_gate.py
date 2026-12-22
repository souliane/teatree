"""Refuse a repository write that reproduces the operator's own words.

``handle_block_verbatim_operator_paste`` refuses a Bash command that writes text
to a repository (a commit message, an issue or merge-request body, title or
note, a review comment, a raw API write, a ``t3`` writer) when that text
reproduces a message the operator sent in this session, read from the session
transcript. The detection lives in the pure ``teatree.hooks.verbatim_paste``
leaf and the surface decision in ``teatree.hooks.verbatim_paste_surface``; this
module owns only the hook wiring and the ``permissionDecision`` JSON.

It is not a term-list or visibility gate and shares no code with them: the
operator's words stay off a private repository as much as a public one, so no
destination is exempt, and retiring the term-list gates leaves this one intact
(pinned by ``TestTheGateStandsAlone``).

A repository write the gate cannot evaluate is refused, naming the error. An
error before the command is known to be a repository write, or on a command that
writes to no repository, passes with a loud note, so a defect here never blocks
ordinary shell work; the audit write is best-effort and never decides.

Cold-import safe: the module top imports only stdlib plus the already-extracted
``hooks/scripts`` siblings, never Django / ``teatree.core``. The pure
``teatree.hooks`` leaves are imported inside the shared
``teatree_src.teatree_src_on_path`` bootstrap.
"""

import sys

from hooks.scripts.hook_context import resolve_cwd_repo
from hooks.scripts.owner_prompts import owner_messages
from hooks.scripts.pretooluse_deny import emit_pretooluse_deny
from hooks.scripts.teatree_src import teatree_src_on_path as _teatree_src_on_path


def handle_block_verbatim_operator_paste(data: dict) -> bool:
    """Refuse a repository write whose text reproduces the operator's own words."""
    try:
        with _teatree_src_on_path():
            return _run_verbatim_paste_pretool(data)
    except Exception as exc:  # noqa: BLE001 — raised before the command was classified: pass, loudly
        sys.stderr.write(
            "[teatree] NOTE: verbatim operator-paste gate hit an internal error "
            f"({type(exc).__name__}: {exc}); the command passed. This is NOT a clean scan.\n"
        )
        return False


def _command(data: dict) -> str | None:
    tool_input = data.get("tool_input", {}) or {}
    if data.get("tool_name", "") != "Bash" or not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command", "")
    return command if isinstance(command, str) else None


def _deny(reason: str) -> bool:
    return emit_pretooluse_deny(reason, gate_id="verbatim_operator_paste")


def _deny_unevaluated(exc: Exception) -> bool:
    cause = str(exc).split(". ", 1)[0]
    return _deny(
        "BLOCKED: verbatim operator-paste gate. This repository write could not be checked against "
        f"the operator's own words ({type(exc).__name__}: {cause}). This is a fault in the gate, not a verdict "
        "on the text, so rewording does not help: report the error above so the gate is fixed."
    )


def _run_verbatim_paste_pretool(data: dict) -> bool:
    """Inner body — assumes ``teatree`` is already importable."""
    from teatree.hooks import verbatim_paste_surface

    command = _command(data)
    if command is None:
        return False
    text = verbatim_paste_surface.repository_write_text(command, resolve_cwd_repo(data))
    if text is None:
        return False
    try:
        return _judge(text, str(data.get("transcript_path", "")))
    except Exception as exc:  # noqa: BLE001 — a repository write that cannot be evaluated is refused
        return _deny_unevaluated(exc)


def _judge(text: str, transcript_path: str) -> bool:
    from teatree.hooks import verbatim_paste

    verdict = verbatim_paste.scan_body(text, operator_messages=owner_messages(transcript_path))
    if verdict.outcome == verbatim_paste.UNKNOWN:
        verbatim_paste.log_decision(decision="unknown", verdict=verdict)
        sys.stderr.write(verbatim_paste.format_unknown_message(verdict))
        return False
    if verdict.outcome == verbatim_paste.REPRODUCED:
        verbatim_paste.log_decision(decision="blocked", verdict=verdict)
        return _deny(verbatim_paste.format_block_message(verdict))
    return False
