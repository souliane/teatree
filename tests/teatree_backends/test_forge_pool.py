"""The process-wide forge pool: one connection serves the public clients' calls."""

from collections.abc import Iterator
from unittest.mock import patch

import pytest

from teatree.backends.forge_pool import FORGE_POOL_MAX_CONNECTIONS, close_forge_clients, forge_connections
from teatree.backends.gitlab.http_client import GitLabHTTPClient
from tests._forge_server import forge_server

_CALLS = 50


@pytest.fixture(autouse=True)
def _fresh_pool() -> Iterator[None]:
    close_forge_clients()
    yield
    close_forge_clients()


def test_fifty_sequential_gitlab_calls_open_exactly_one_connection() -> None:
    with forge_server() as server:
        client = GitLabHTTPClient(token="test", base_url=f"{server.base}/api/v4")
        for _ in range(_CALLS):
            assert client.get_json("projects/1") == {"ok": True}

        assert server.connections == 1


def test_fifty_sequential_calls_across_three_gitlab_clients_open_exactly_one_connection() -> None:
    with forge_server() as server:
        clients = [GitLabHTTPClient(token="test", base_url=f"{server.base}/api/v4") for _ in range(3)]
        for call in range(_CALLS):
            assert clients[call % 3].get_json("projects/1") == {"ok": True}

        assert server.connections == 1


def test_the_pool_is_built_with_the_four_connection_cap() -> None:
    with patch("teatree.backends.forge_pool.ForgeConnections") as pool:
        forge_connections()

    pool.assert_called_once_with(max_connections=FORGE_POOL_MAX_CONNECTIONS)
    assert FORGE_POOL_MAX_CONNECTIONS == 4
