import json
import re
from pathlib import Path
from typing import Any

import yaml

from teatree.llm.claude_settings_template import MARKETPLACE_NAME
from teatree.utils.run import run_checked

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_claude_wrapper_declares_the_package_identity() -> None:
    claude = _json(_REPO_ROOT / ".claude-plugin" / "plugin.json")

    assert claude["name"] == "t3"
    assert {"description", "author", "keywords", "userConfig"} <= set(claude)


def test_the_wrapper_uses_one_mcp_definition() -> None:
    mcp = _json(_REPO_ROOT / ".mcp.json")

    assert list(mcp["mcpServers"]) == ["teatree"]


def test_repo_marketplace_points_at_the_same_portable_package() -> None:
    marketplace = _json(_REPO_ROOT / ".claude-plugin" / "marketplace.json")

    assert marketplace["name"] == MARKETPLACE_NAME
    assert [(plugin["name"], plugin["source"]) for plugin in marketplace["plugins"]] == [("t3", ".")]


def test_every_plugin_id_the_repository_cites_names_the_one_marketplace() -> None:
    tracked = run_checked(["git", "-C", str(_REPO_ROOT), "ls-files", "-z"]).stdout.split("\0")
    cited: dict[str, set[str]] = {}
    for name in filter(None, tracked):
        if name.startswith(("docs/plans/", "tests/")) or name.endswith((".png", ".jpg", ".gz", ".ico", ".woff2")):
            continue
        try:
            text = (_REPO_ROOT / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for marketplace in re.findall(r"\bt3@([a-z][a-z0-9-]*)(?![a-z0-9_-])", text):
            cited.setdefault(marketplace, set()).add(name)

    assert set(cited) <= {MARKETPLACE_NAME}, cited


def test_every_packaged_skill_has_valid_named_yaml_frontmatter() -> None:
    skill_paths = sorted((_REPO_ROOT / "skills").rglob("SKILL.md"))

    assert skill_paths
    for path in skill_paths:
        opening, frontmatter, _body = path.read_text(encoding="utf-8").split("---", 2)
        assert opening == ""
        parsed = yaml.safe_load(frontmatter)
        assert isinstance(parsed, dict), path
        assert isinstance(parsed.get("name"), str), path
        assert parsed["name"].strip(), path
