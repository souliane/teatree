import tempfile
from contextlib import closing
from pathlib import Path

import pytest

from teatree.utils.staged_socket import bind_staged


class TestBindingASocket:
    @pytest.mark.parametrize(("asked", "mode"), [({}, 0o600), ({"mode": 0o666}, 0o666)])
    def test_a_socket_is_owner_only_unless_the_caller_asks_for_more(self, asked: dict[str, int], mode: int) -> None:
        with tempfile.TemporaryDirectory(prefix="sbx") as scratch:
            path = Path(scratch) / "listening.sock"
            listener = bind_staged(path, backlog=1, **asked)
            with closing(listener):
                assert path.stat().st_mode & 0o777 == mode
                assert not path.with_suffix(".tmp").exists()

    def test_a_failing_hook_leaves_neither_the_staged_nor_the_final_socket(self) -> None:
        def refuse(staged: Path) -> None:
            raise FileExistsError(staged)

        with tempfile.TemporaryDirectory(prefix="sbx") as scratch:
            with pytest.raises(FileExistsError):
                bind_staged(Path(scratch) / "listening.sock", backlog=1, before_reveal=refuse)
            assert list(Path(scratch).iterdir()) == []
