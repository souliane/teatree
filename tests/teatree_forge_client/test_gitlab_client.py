from collections.abc import Callable

import httpx
import pytest

from teatree.forge_client import gitlab_client
from tests._outbound_wire import FORGE_HOST, OTHER_HOST_URL, redirecting_the_forge_to, tap_wire

_FAKE_CREDENTIAL = "not-a-real-credential"


@pytest.mark.parametrize("read", [gitlab_client.gitlab_get, gitlab_client.gitlab_get_list])
def test_a_read_is_never_redirected_to_another_host_with_the_token(
    read: Callable[..., object], monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = tap_wire(monkeypatch, redirecting_the_forge_to(OTHER_HOST_URL))

    with httpx.Client(follow_redirects=True) as borrowed, pytest.raises(httpx.HTTPStatusError):
        read("/projects/1/merge_requests", client=borrowed, token=_FAKE_CREDENTIAL)

    assert [request.url.host for request in wire] == [FORGE_HOST]


def test_a_write_answered_with_a_redirect_comes_back_unfollowed(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = tap_wire(monkeypatch, redirecting_the_forge_to(OTHER_HOST_URL))

    with httpx.Client(follow_redirects=True) as borrowed:
        response = gitlab_client.gitlab_request(
            "PUT", "/projects/1/issues/2", client=borrowed, token=_FAKE_CREDENTIAL, body={"labels": "a"}
        )

    assert response.status_code == httpx.codes.FOUND
    assert [request.url.host for request in wire] == [FORGE_HOST]
