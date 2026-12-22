"""Frames carry JSON and file descriptors between the worker and a runner, and refuse anything else."""

import os
import socket
import struct
from collections.abc import Iterator
from contextlib import closing

import pytest

from teatree.agent_sandbox import protocol


@pytest.fixture
def pair() -> Iterator[tuple[socket.socket, socket.socket]]:
    left, right = socket.socketpair()
    with closing(left), closing(right):
        yield left, right


class TestFrames:
    def test_a_frame_arrives_as_it_was_sent(self, pair: tuple[socket.socket, socket.socket]) -> None:
        protocol.send_frame(pair[0], {"target": "claude", "argv": ["--print"]})

        assert protocol.recv_frame(pair[1]) == ({"target": "claude", "argv": ["--print"]}, [])

    def test_a_descriptor_sent_with_a_frame_is_usable_on_the_other_side(
        self, pair: tuple[socket.socket, socket.socket]
    ) -> None:
        reader, writer = os.pipe()
        try:
            protocol.send_frame(pair[0], {"run": 1}, fds=[writer])
            _frame, received = protocol.recv_frame(pair[1], max_fds=1)
            try:
                os.write(received[0], b"through the socket")
            finally:
                protocol.close_all(received)
            os.close(writer)
            assert os.read(reader, 100) == b"through the socket"
        finally:
            os.close(reader)

    def test_a_descriptor_nobody_asked_for_is_dropped(self, pair: tuple[socket.socket, socket.socket]) -> None:
        reader, writer = os.pipe()
        try:
            protocol.send_frame(pair[0], {"run": 1}, fds=[reader])

            assert protocol.recv_frame(pair[1], max_fds=0) == ({"run": 1}, [])
        finally:
            os.close(reader)
            os.close(writer)

    def test_a_frame_over_the_limit_is_refused_before_it_is_sent(
        self, pair: tuple[socket.socket, socket.socket]
    ) -> None:
        with pytest.raises(protocol.FrameError, match="over the"):
            protocol.send_frame(pair[0], {"argv": "x" * protocol.MAX_FRAME_BYTES})

    def test_a_peer_announcing_an_oversized_frame_is_refused(self, pair: tuple[socket.socket, socket.socket]) -> None:
        pair[0].sendall(struct.pack(">I", protocol.MAX_FRAME_BYTES + 1))

        with pytest.raises(protocol.FrameError, match="over the"):
            protocol.recv_frame(pair[1])

    def test_a_frame_that_is_not_a_json_object_is_refused(self, pair: tuple[socket.socket, socket.socket]) -> None:
        pair[0].sendall(struct.pack(">I", 7) + b"[1,2,3]")

        with pytest.raises(protocol.FrameError, match="JSON object"):
            protocol.recv_frame(pair[1])

    def test_a_peer_closing_mid_frame_is_an_error_not_a_hang(self, pair: tuple[socket.socket, socket.socket]) -> None:
        pair[0].sendall(struct.pack(">I", 50) + b"{")
        pair[0].shutdown(socket.SHUT_WR)

        with pytest.raises(protocol.FrameError, match="mid-frame"):
            protocol.recv_frame(pair[1])

    def test_a_peer_closing_before_any_frame_is_an_error(self, pair: tuple[socket.socket, socket.socket]) -> None:
        pair[0].shutdown(socket.SHUT_WR)

        with pytest.raises(protocol.FrameError, match="closed the connection"):
            protocol.recv_frame(pair[1])

    def test_closing_a_descriptor_that_is_already_closed_is_not_an_error(self) -> None:
        protocol.close_all([10**6])
