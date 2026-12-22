"""The hook config files prek reads at a project's root, in its own precedence (measured on prek 0.4.10 and 0.5.3)."""

import stat
from pathlib import Path
from typing import Any, Final

import tomli
import yaml
from yaml.nodes import Node, ScalarNode

HOOK_CONFIG: Final = ".pre-commit-config.yaml"
PREK_CONFIG_NAMES: Final = ("prek.toml", HOOK_CONFIG, ".pre-commit-config.yml")
UNPARSABLE: Final = (yaml.YAMLError, tomli.TOMLDecodeError)


def root_config(root: Path) -> Path | None:
    """The config prek reads at *root*, ``None`` when it holds none."""
    for name in PREK_CONFIG_NAMES:
        path = root / name
        try:
            if stat.S_ISREG(path.stat().st_mode):
                return path
        except FileNotFoundError:
            continue
    return None


class _HookConfigLoader(yaml.SafeLoader):
    def compose_node(self, parent: Node | None, index: Node | int | None) -> Node:
        node = super().compose_node(parent, index)
        if (
            isinstance(index, ScalarNode)
            and index.value == "rev"
            and isinstance(node, ScalarNode)
            and node.tag in self.yaml_constructors
        ):
            return ScalarNode(self.DEFAULT_SCALAR_TAG, node.value, node.start_mark, node.end_mark, node.style)
        return node


def _yaml_config(text: str) -> object:
    loader = _HookConfigLoader(text)
    try:
        return loader.get_single_data()
    except (ValueError, OverflowError, TypeError, KeyError, IndexError, AttributeError, RecursionError) as exc:
        raise yaml.YAMLError(str(exc)) from exc
    finally:
        loader.dispose()


def parsed_config(name: str, text: str) -> dict[Any, Any]:
    config = tomli.loads(text) if name.endswith(".toml") else _yaml_config(text)
    if not isinstance(config, dict):
        msg = f"{name}: expected a top-level mapping"
        raise yaml.YAMLError(msg)
    return config
