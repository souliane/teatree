"""The two static caps are gone, and nothing quietly brings them back."""

from functools import cache
from pathlib import Path

import pytest

from teatree.deploy_layout import DEPLOY_DIR
from teatree.instance_packages import INSTANCE_DIRS

REPO = Path(__file__).resolve().parents[2]
CORE = REPO
SWEPT_ROOTS = (
    REPO / "src",
    REPO / "skills",
    CORE / "src",
    CORE / "skills",
    CORE / DEPLOY_DIR,
    CORE / "hooks",
)
SWEPT_SUFFIXES = frozenset({".py", ".md", ".sh", ".toml", ".txt", ".yaml", ".yml", ".json"})

OPERATOR_CAP = "_".join(("headless", "agent", "max", "live"))
OPERATOR_CAP_MODULE = "_".join(("headless", "agent", "cap"))
STACK_CAP = "_".join(("max", "concurrent", "local", "stacks"))
REMOVED_GATE_NAMES = (
    "_".join(("acquire", "or", "enqueue")),
    "_".join(("start", "services", "or", "enqueue")),
    "_".join(("check", "local", "stack", "limit")),
    "_".join(("resolve", "max", "concurrent", "local", "stacks")),
    "_".join(("reap", "idle", "stacks")),
    "".join(("LocalStack", "Limit", "ExceededError")),
)

#: The only places that must still name a removed setting: the manifest of retired keys that tells an operator why the
#: key is refused.
ALLOWED_MENTIONS = {
    OPERATOR_CAP: set(),
    STACK_CAP: {
        CORE / "src" / "teatree" / "config" / "declared_keys.txt",
        CORE / "src" / "teatree" / "config" / "known_settings.py",
    },
}


@cache
def _swept_texts() -> dict[Path, str]:
    return {
        path: path.read_text(encoding="utf-8", errors="ignore")
        for root in SWEPT_ROOTS
        for path in root.rglob("*")
        if path.is_file() and path.suffix in SWEPT_SUFFIXES and "__pycache__" not in path.parts
    }


def _files_naming(name: str) -> set[Path]:
    return {path for path, text in _swept_texts().items() if name in text}


def test_the_sweep_reads_real_files() -> None:
    assert len(_swept_texts()) > 500


@pytest.mark.parametrize("name", [OPERATOR_CAP, STACK_CAP])
def test_a_removed_static_cap_is_named_only_where_its_removal_needs_it(name: str) -> None:
    assert _files_naming(name) == ALLOWED_MENTIONS[name]


@pytest.mark.parametrize("name", [OPERATOR_CAP_MODULE, *REMOVED_GATE_NAMES])
def test_a_removed_cap_module_or_gate_function_is_named_nowhere(name: str) -> None:
    assert _files_naming(name) == set()


def test_the_operator_cap_module_file_is_gone() -> None:
    assert not [directory for directory in INSTANCE_DIRS if (REPO / directory / f"{OPERATOR_CAP_MODULE}.py").exists()]
