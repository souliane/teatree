"""Plant the hook tier's loop registry the way a session that owned the loop slot left it."""

import json

from hooks.scripts.loop_registry_path import loop_registry_path


def write_loop_registry(registry: dict[str, dict]) -> None:
    path = loop_registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(registry, indent=2, sort_keys=True), encoding="utf-8")
