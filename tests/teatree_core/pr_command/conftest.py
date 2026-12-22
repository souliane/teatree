"""Package-local fixtures for the pr-command test package.

Preserves the autouse overlay-cache reset that wrapped every test in the
former monolithic ``tests/teatree_core/test_pr_command.py``
"""

from collections.abc import Iterator
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _hermetic_guard_rail_ratchet() -> Iterator[None]:
    """Answer the ship-seam ratchet with an unchanged inventory, so no test here depends on an ambient git ref."""
    with patch("teatree.core.gates.guard_rail_ratchet_gate._inventories", return_value=({}, {})):
        yield


@pytest.fixture(autouse=True)
def _ship_head_self_reviewed(self_reviewed_ship_head: None) -> None:
    """Every test here is about another ship concern; the pre-open self-review gate has its own tests."""
