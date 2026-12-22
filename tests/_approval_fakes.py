"""The forge's answer to whether a colleague approved a merge request's head or its merge queue holds it."""

from contextlib import AbstractContextManager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

_OVERLAYS = "teatree.core.review.approved_head.get_all_overlays"


def _overlays(approver: str, car: str | None) -> dict[str, SimpleNamespace]:
    return {"instance": SimpleNamespace(approved_at_head=lambda _url, _head: approver, train_car=lambda _url: car)}


def forge_holding(*, approver: str = "", car: str | None = "") -> AbstractContextManager[MagicMock]:
    """Every head approved by *approver* (``""``: nobody) and in the merge queue entry *car* (``None``: unread)."""
    return patch(_OVERLAYS, return_value=_overlays(approver, car))


def no_head_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """For tests about something else: nobody approved any head and no merge queue holds one."""
    monkeypatch.setattr(_OVERLAYS, lambda: _overlays("", ""))
