"""The JSON a slot hands a hook the worker runs: its paths and session name are the run's own or are dropped."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

SESSION_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}")


@dataclass(frozen=True, slots=True)
class HookRoots:
    workspaces: Path
    transcripts: tuple[Path, ...] = ()


def _inside(value: object, roots: tuple[Path, ...]) -> bool:
    if not isinstance(value, str) or not value:
        return False
    resolved = Path(value).resolve()
    return any(resolved.is_relative_to(root.resolve()) for root in roots)


def _acceptable(key: str, value: object, roots: HookRoots) -> bool:
    match key:
        case "session_id":
            return isinstance(value, str) and SESSION_ID.fullmatch(value) is not None
        case "cwd":
            return _inside(value, (roots.workspaces,))
        case "transcript_path":
            return _inside(value, (roots.workspaces, *roots.transcripts))
        case _:
            return True


def screen_hook_input(raw: bytes, roots: HookRoots) -> bytes:
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(payload, dict):
        return raw
    kept = {key: value for key, value in payload.items() if _acceptable(key, value, roots)}
    return raw if kept == payload else json.dumps(kept).encode()
