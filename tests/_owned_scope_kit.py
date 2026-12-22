from types import SimpleNamespace

import pytest

from teatree.core import overlay_loader


def declare_owned_scope(monkeypatch: pytest.MonkeyPatch, owned: dict[str, list[str]]) -> None:
    """One registered overlay that holds a push outside *owned*; an empty scope declares nothing."""
    config = SimpleNamespace(owned_repos=owned, require_owned_repo_approval=bool(owned))
    monkeypatch.setattr(overlay_loader, "get_all_overlays", lambda: {"acme": SimpleNamespace(config=config)})
