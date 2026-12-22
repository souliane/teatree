"""Keep the shared hook manifest portable to Codex's Rust regex engine."""

import json
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_LOOKAROUND_OR_BACKREFERENCE = re.compile(r"\(\?(?:[=!]|<[=!])|\\(?:[1-9]|k[<{])")


def test_shipped_hook_matchers_avoid_lookarounds_and_backreferences() -> None:
    manifest = json.loads((_ROOT / "hooks/factory-hooks.json").read_text(encoding="utf-8"))
    incompatible = [
        (event, matcher)
        for event, registrations in manifest["hooks"].items()
        for registration in registrations
        if (matcher := registration.get("matcher")) and _LOOKAROUND_OR_BACKREFERENCE.search(matcher)
    ]

    assert incompatible == []
