"""The committed harness settings the factory applies: the template, and the hook set only a factory home registers."""

import json
from pathlib import Path
from typing import NotRequired, TypedDict

from teatree.deploy_layout import HEADLESS_SETTINGS_TEMPLATE

TEMPLATE_RELATIVE = Path(HEADLESS_SETTINGS_TEMPLATE)
FACTORY_HOOKS_RELATIVE = Path("hooks/factory-hooks.json")
TREE_ROOT_TOKEN = "${FACTORY_SRC_DIR}"  # noqa: S105 — the placeholder the template carries, no secret

PLUGIN_NAME = "t3"
MARKETPLACE_NAME = "souliane"
PLUGIN_ID = f"{PLUGIN_NAME}@{MARKETPLACE_NAME}"


def shipped_template_path() -> Path:
    """The template in the source tree this package runs from."""
    return Path(__file__).resolve().parents[3] / TEMPLATE_RELATIVE


def shipped_attribution_settings() -> dict[str, dict[str, str]]:
    """The template's ``attribution`` setting as a settings fragment: nothing is added to a commit or a PR body.

    Without it the harness tells the agent to end each commit message with a co-author trailer. A template that
    cannot be read raises, so no factory ``claude`` child starts on that default.
    """
    return attribution_settings(shipped_template_path().parents[1])


def attribution_settings(root: Path) -> dict[str, dict[str, str]]:
    """The ``attribution`` fragment of the template in the tree at *root*; a template that cannot be read raises."""
    template = json.loads((root / TEMPLATE_RELATIVE).read_text(encoding="utf-8"))
    return {"attribution": template["attribution"]}


class HookCommand(TypedDict):
    type: str
    command: str
    timeout: NotRequired[int]


class HookEntry(TypedDict):
    matcher: NotRequired[str]
    hooks: list[HookCommand]


class HookSettings(TypedDict):
    hooks: dict[str, list[HookEntry]]


def factory_hook_settings(root: Path) -> HookSettings:
    """The hook set rooted at the tree at *root*: a factory home's only way in, as the laptop plugin carries none."""
    manifest: dict[str, list[HookEntry]] = json.loads((root / FACTORY_HOOKS_RELATIVE).read_text(encoding="utf-8"))[
        "hooks"
    ]
    return HookSettings(
        hooks={event: [_rooted_entry(entry, root) for entry in entries] for event, entries in manifest.items()}
    )


def _rooted_entry(entry: HookEntry, root: Path) -> HookEntry:
    hooks = [_rooted_command(hook, root) for hook in entry["hooks"]]
    return HookEntry(matcher=entry["matcher"], hooks=hooks) if "matcher" in entry else HookEntry(hooks=hooks)


def _rooted_command(hook: HookCommand, root: Path) -> HookCommand:
    rooted = HookCommand(type=hook["type"], command=hook["command"].replace(TREE_ROOT_TOKEN, str(root)))
    if "timeout" in hook:
        rooted["timeout"] = hook["timeout"]
    return rooted
