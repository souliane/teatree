"""The verified caller of an HTTPS request is read off its state; any other request has none."""

from types import SimpleNamespace

import pytest

from teatree.mcp.access import LOCAL_ADMIN, Caller
from teatree.mcp.transport_caller import CALLER_STATE, transport_caller


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        (SimpleNamespace(state=SimpleNamespace(**{CALLER_STATE: LOCAL_ADMIN})), LOCAL_ADMIN),
        (SimpleNamespace(state=SimpleNamespace(**{CALLER_STATE: "someone"})), None),
        (SimpleNamespace(state=SimpleNamespace()), None),
        (None, None),
    ],
    ids=["verified", "not-a-caller", "unsigned", "stdio"],
)
def test_the_caller_is_the_one_the_sign_in_stored_on_the_request(request_: object, expected: Caller | None) -> None:
    assert transport_caller(request_) == expected
