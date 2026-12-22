"""A fresh clone installs the plugin: every marketplace source is a path the repository tracks.

``/plugin marketplace add <this repo>`` resolves each plugin ``source`` against the marketplace root. A source
that exists only on one machine (an ignored link made by a local setup step) fails on a clean clone.
"""

import json
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]


def _tracked(path: str) -> bool:
    listed = subprocess.run(
        [
            "git",
            "-C",
            str(_ROOT),
            "ls-files",
            "--error-unmatch",
            "--",
            f"{path.rstrip('/')}/.claude-plugin/plugin.json",
        ],
        capture_output=True,
        check=False,
    )
    return listed.returncode == 0


def test_every_plugin_source_is_a_tracked_plugin_root() -> None:
    marketplace = json.loads((_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    untracked = [plugin["source"] for plugin in marketplace["plugins"] if not _tracked(plugin["source"])]
    assert untracked == []
