import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from teatree.agents import live_mailbox
from teatree.agents.live_registry import reset_shared_registries
from teatree.paths import CONTROL_DB_DIR_ENV


@pytest.fixture
def control_dir(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="t3l-", dir="/tmp") as root:
        monkeypatch.setenv(CONTROL_DB_DIR_ENV, root)
        monkeypatch.setattr(live_mailbox, "live_dir", lambda: Path(root) / "live")
        monkeypatch.setattr(
            "teatree.core.management.commands.live._named", lambda task: {"title": f"task {task}", "link": ""}
        )
        yield Path(root)
    reset_shared_registries()


@pytest.fixture
def live_dir(control_dir: Path) -> Path:
    return control_dir / "live"


@pytest.fixture
def task_list_without_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.management.commands.live._task_list_status", lambda _task: "no such task")
