"""Forge-post body extraction for the AI-signature gate.

The "No AI Signature on Posts Made on the User's Behalf" rule is enforced by
the ``handle_block_ai_signature`` PreToolUse gate in
``hooks/scripts/ai_signature_guard.py``. The matching (the position-anchored trailer
detection) lives in :mod:`teatree.hooks.ai_signature_scan`; this module owns the
other half — deciding whether a Bash command is a forge-post surface and
pulling the body out of it.

It reuses the SAME canonical command parser (:mod:`teatree.hooks._command_parser`)
as the quote-scanner and bare-reference gates,
rather than a second hand-rolled regex parser, so every forge-post form is covered
at once: ``gh pr``/``gh issue``, ``glab mr``/``glab issue``, notes and comments, and
the ``--body``, ``-b``, ``-d`` and heredoc body forms.

This module is the public seam the hook router (which lives outside the
``teatree`` package and so cannot import ``_command_parser`` directly) imports —
the same parser the quote-scanner gate reads.
"""

import sys
from pathlib import Path

from teatree.config import overlay_code_defaults
from teatree.hooks._command_parser import extract_bash_payload, is_publish_command
from teatree.hooks._parser_primitives import is_fail_closed_sentinel
from teatree.hooks.ai_signature_scan import scan_commit_message
from teatree.utils.close_keywords import namespace_is_banned
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.run import TimeoutExpired, run_allowed_to_fail

_REMOTE_TIMEOUT_SECONDS = 5


def extract_forge_post_body(command: str, cwd: Path | None = None) -> str | None:
    """Return the scannable forge-post body of a Bash ``command``, or ``None``.

    ``None`` means no readable forge-post body remains. Parser reasons are
    removed line by line so readable fragments still reach the signature scan.

    :func:`is_publish_command` recognises the whole forge-post command class
    (``gh pr/issue create/edit/comment``, ``glab mr/issue create/update/note``,
    ``git commit``, and the ``gh``/``glab api`` WRITE paths). :func:`extract_bash_payload`
    pulls the body out of every flag form (``--body``/``--description``/
    ``--message``/``-b``/``-m``, ``--body-file``/``--file``/``-F``, ``-d``/
    ``--field`` JSON, heredocs). ``fail_closed_body_file=False`` keeps the
    fail-open posture on an unreadable ``gh``/``glab`` body file.
    """
    if not is_publish_command(command):
        return None
    payload = extract_bash_payload(command, fail_closed_body_file=False, cwd=cwd)
    return "\n".join(line for line in payload.split("\n") if not is_fail_closed_sentinel(line)) or None


def format_block_message(finding: str) -> str:
    """The gate's deny for a scan that found a banned trailer, carrying the scanner summary."""
    return (
        "BLOCKED: AI-signature / banned trailer in the PR body or commit message. "
        f"Remove it before creating the PR/commit (BLUEPRINT §17.6 gate 15).\n{finding}"
    )


def _closing_references_banned(cwd: Path | None) -> bool:
    patterns = overlay_code_defaults.cold_close_trailer_banned_namespaces()
    if patterns is None:
        sys.stderr.write(
            "[teatree] NOTE: the closing-keyword namespaces could not be read; closing keywords were not checked.\n"
        )
        return False
    if not patterns:
        return False
    try:
        remote = run_allowed_to_fail(
            ["git", "remote", "get-url", "origin"], cwd=cwd, expected_codes=None, timeout=_REMOTE_TIMEOUT_SECONDS
        )
    except (OSError, TimeoutExpired):
        return True
    slug = slug_from_remote(remote.stdout.strip()) if remote.returncode == 0 else ""
    return not slug or namespace_is_banned(slug, patterns)


def commit_findings(message: str, cwd: Path | None) -> list[tuple[int, str, str]]:
    """What a commit message may not carry: any co-author line and, in a banned namespace, a closing keyword."""
    return scan_commit_message(message, closing_references=_closing_references_banned(cwd))
