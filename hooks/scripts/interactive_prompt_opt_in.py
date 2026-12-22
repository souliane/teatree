#!/usr/bin/env python3
"""UserPromptSubmit: a prompt that starts with the opt-in command (``session_opt_in.typed_opt_in``) opts the session in.

The harness expands a typed plugin command inline, so neither the ``Skill`` tool call nor ``InstructionsLoaded``
sees it. This is the only prompt hook: it reads no transcript, writes no context, and returns at once for any
other prompt.
"""

import json
import sys
from pathlib import Path

if str(Path(__file__).resolve().parents[2]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hooks.scripts.session_opt_in import typed_opt_in


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        return 0
    if not isinstance(payload, dict) or not typed_opt_in(payload.get("prompt")):
        return 0
    session_id = payload.get("session_id")
    if isinstance(session_id, str) and session_id:
        from hooks.scripts.engagement import engage

        engage(session_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
