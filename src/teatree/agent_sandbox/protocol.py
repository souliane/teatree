"""Length-prefixed JSON frames over a unix socket; file descriptors ride the header of a frame."""

import contextlib
import json
import os
import socket
import struct
from collections.abc import Mapping, Sequence

HELLO = "factory-agent-sandbox/1"
MAX_FRAME_BYTES = 8 * 1024 * 1024
_HEADER = struct.Struct(">I")

type Frame = dict[str, object]


class FrameError(Exception):
    pass


def canonical(payload: Mapping[str, object]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def close_all(fds: Sequence[int]) -> None:
    for descriptor in fds:
        try:
            os.close(descriptor)
        except OSError:
            continue


def send_frame(sock: socket.socket, payload: Mapping[str, object], fds: Sequence[int] = ()) -> None:
    body = canonical(payload)
    if len(body) > MAX_FRAME_BYTES:
        msg = f"a frame of {len(body)} bytes is over the {MAX_FRAME_BYTES} limit"
        raise FrameError(msg)
    header = _HEADER.pack(len(body))
    if fds:
        socket.send_fds(sock, [header], list(fds))
    else:
        sock.sendall(header)
    sock.sendall(body)


def _read_exactly(sock: socket.socket, size: int, fds: list[int], max_fds: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk, received, _flags, _address = socket.recv_fds(sock, size - len(data), max_fds)
        fds.extend(received)
        if not chunk:
            msg = "the peer closed the connection mid-frame" if data else "the peer closed the connection"
            raise FrameError(msg)
        data.extend(chunk)
    return bytes(data)


def _length_of(header: bytes) -> int:
    (length,) = _HEADER.unpack(header)
    if length > MAX_FRAME_BYTES:
        msg = f"a frame of {length} bytes is over the {MAX_FRAME_BYTES} limit"
        raise FrameError(msg)
    return length


def _object_of(body: bytes) -> Frame:
    payload = json.loads(body)
    if not isinstance(payload, dict):
        msg = "a frame must be a JSON object"
        raise FrameError(msg)
    return payload


def recv_frame(sock: socket.socket, *, max_fds: int = 0) -> tuple[Frame, list[int]]:
    fds: list[int] = []
    try:
        length = _length_of(_read_exactly(sock, _HEADER.size, fds, max_fds))
        payload = _object_of(_read_exactly(sock, length, fds, 0))
    except (OSError, ValueError, FrameError) as exc:
        close_all(fds)
        raise FrameError(str(exc)) from exc
    return payload, fds


def refuse(conn: socket.socket, reason: str) -> None:
    with contextlib.suppress(OSError, FrameError):
        send_frame(conn, {"refused": reason})
