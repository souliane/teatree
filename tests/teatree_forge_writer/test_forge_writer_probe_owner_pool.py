"""The owner-pool row says whether the writer can send an owner approval, and a deploy never waits on it."""

import pytest

from teatree.box_probe.box_probe_rows import State
from teatree.forge_writer.probe.rows import OWNER_POOL_CHECK, owner_pool_row

_FINGERPRINT = "sha256:0123456789abcdef"


def _pool(**fields: str) -> dict:
    return {"owner_pool": {"problem": "", "source": "", "error_class": "", "handle": "", "until": "", **fields}}


@pytest.mark.parametrize(
    ("health", "state", "detail"),
    [
        (_pool(handle="an-admin", until="2026-12-31", fingerprint=_FINGERPRINT), State.OK, "holds an-admin until"),
        (_pool(problem="owner pool is not loaded"), State.WARN, "is not read yet: owner pool is not loaded"),
        (
            _pool(
                problem="the owner pool secret or its account, scopes and expiry could not be verified (invalid)",
                error_class="invalid",
            ),
            State.RED,
            "no owner approval can be sent: the owner pool secret",
        ),
        (
            _pool(handle="an-admin", until="2026-01-01", problem="the owner pool authorization or token has expired"),
            State.RED,
            "has expired",
        ),
        ({}, State.WARN, "does not report its owner pool"),
        (None, State.WARN, "does not report its owner pool"),
    ],
)
def test_the_row_reads_the_pool_the_writer_reports(health: dict | None, state: State, detail: str) -> None:
    row = owner_pool_row(health)

    assert (row.check, row.state) == (OWNER_POOL_CHECK, state)
    assert detail in row.detail
    assert _FINGERPRINT not in row.detail
