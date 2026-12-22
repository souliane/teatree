"""Operator client request shapes for live pause and resume."""

import socket
import tempfile
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agents import live_client
from teatree.agents.live_client import LiveClient, LiveDeliveryUnknownError, LiveOfflineError


def test_pause_uses_the_fenced_operator_command() -> None:
    client = LiveClient()
    with patch.object(client, "_operator_command", return_value={"outcome": "paused"}) as send:
        receipt = client.pause(7, "pause", command_id="slack:one", wait=10)

    assert receipt["outcome"] == "paused"
    request = send.call_args.args[0]
    assert (request.method, request.task, request.text, request.command_id, request.wait) == (
        "live.pause",
        7,
        "pause",
        "slack:one",
        10,
    )


def test_resume_asks_the_first_worker_that_answers() -> None:
    answers = {"a": live_client._UnreachableError("nothing listens"), "b": {"task": 7, "outcome": "resumed"}}

    def call(worker: Path, request: dict[str, object], *, timeout: float) -> object:
        assert request == {"method": "live.resume", "task": 7}
        answer = answers[worker.stem]
        if isinstance(answer, Exception):
            raise answer
        return answer

    client = LiveClient()
    with (
        patch.object(client, "workers", return_value=[Path("a.sock"), Path("b.sock")]),
        patch.object(LiveClient, "_call", side_effect=call),
    ):
        assert client.resume(7) == {"task": 7, "outcome": "resumed"}
    assert "a" in client.unreachable


def test_resume_with_no_worker_answering_is_offline() -> None:
    client = LiveClient()
    with patch.object(client, "workers", return_value=[]), pytest.raises(LiveOfflineError):
        client.resume(7)


@pytest.mark.parametrize("answer", ["resumed", ["resumed"], None])
def test_a_resume_answer_that_is_not_an_object_is_an_unknown_delivery_not_a_receipt(answer: object) -> None:
    client = LiveClient()
    with (
        patch.object(client, "workers", return_value=[Path("a.sock")]),
        patch.object(LiveClient, "_call", return_value=answer),
        pytest.raises(LiveDeliveryUnknownError),
    ):
        client.resume(7)


@pytest.mark.parametrize("verb", ["list", "resume"])
def test_a_new_search_with_no_workers_does_not_repeat_a_retired_workers_error(verb: str) -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        live = Path(tmp)
        client = LiveClient(live_dir=live)
        with socket.socket(socket.AF_UNIX) as retired:
            retired.bind(str(live / "retired.sock"))
        with pytest.raises(LiveOfflineError, match="retired"):
            client.sessions()
        search = client.sessions if verb == "list" else partial(client.resume, 7)
        with pytest.raises(LiveOfflineError, match="no worker socket"):
            search()
        assert not client.unreachable


def test_a_refused_worker_socket_is_removed_with_its_owner_record() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        live = Path(tmp)
        with socket.socket(socket.AF_UNIX) as killed:
            killed.bind(str(live / "w-killed.sock"))
        (live / "w-killed.owner").write_text("{}", encoding="ascii")

        with pytest.raises(LiveOfflineError):
            LiveClient(live_dir=live).sessions()
        assert list(live.iterdir()) == []
