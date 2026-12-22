"""The mailbox address and key names have one home, and the worker's bridge takes them from the run it serves."""

import ast
from pathlib import Path

from teatree.agent_sandbox import dispatch
from teatree.agent_sandbox.bridge import HOOK_ENV_NAMES
from teatree.agents import live_delivery
from teatree.agents.live_binding import bound_mailbox_env
from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = Path(live_delivery.__file__).resolve()


def _spellings(root: Path) -> list[str]:
    return [
        f"{path.relative_to(root)}:{node.lineno}"
        for path in python_files(root)
        if path.resolve() != HOME
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and node.value in live_delivery.MAILBOX_ENV_NAMES
    ]


def test_no_module_but_the_home_spells_a_mailbox_name() -> None:
    assert _spellings(SRC) == []


def test_the_scan_sees_a_spelling_when_one_is_there(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(f"NAME = {live_delivery.MAILBOX_AUTH_ENV!r}\n", encoding="utf-8")

    assert _spellings(tmp_path) == ["planted.py:1"]


def test_the_worker_serves_a_bridge_that_takes_the_mailbox_from_the_bound_run_and_never_from_a_hook() -> None:
    assert dispatch.served_bridge_config().mailbox_env is bound_mailbox_env
    assert not set(HOOK_ENV_NAMES) & set(live_delivery.MAILBOX_ENV_NAMES)
