"""``iter_overlay_backends`` builds one :class:`OverlayBackends` per registered overlay."""

from collections.abc import Iterator
from dataclasses import dataclass
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.core import backend_factory


@dataclass
class _Cfg:
    gitlab_url: str = "https://gitlab.com"
    ready_labels: tuple[str, ...] = ()
    exclude_labels: tuple[str, ...] = ()
    stale_threshold_days: int = 3

    def get_gitlab_token(self) -> str:
        return "tok"


@dataclass
class _Overlay:
    name: str
    config: _Cfg


class _StubProvider:
    """Backend provider double — drives ``iter_overlay_backends``' collaborator.

    ``hosts`` / ``messaging`` are either a value to return or an exception
    instance to raise, so a single stub covers the credentials-resolve and
    per-backend-error branches.
    """

    def __init__(self, *, hosts: object = (), messaging: object = None):
        self._hosts = hosts
        self._messaging = messaging

    def get_code_hosts(self, overlay: object) -> object:
        if isinstance(self._hosts, Exception):
            raise self._hosts
        return self._hosts

    def get_messaging(self, overlay: object) -> object:
        if isinstance(self._messaging, Exception):
            raise self._messaging
        return self._messaging


@pytest.fixture(autouse=True)
def _reset_caches() -> Iterator[None]:
    backend_factory.reset_backend_caches()
    yield
    backend_factory.reset_backend_caches()


class TestIterOverlayBackendsEntryPoints:
    def test_collects_python_overlays_with_their_backends(self) -> None:
        overlay = _Overlay("foo", _Cfg(ready_labels=("ready",), exclude_labels=("wip",)))
        with (
            patch.object(backend_factory, "get_all_overlays", return_value={"foo": overlay}),
            patch.object(
                backend_factory,
                "get_backend_provider",
                return_value=_StubProvider(hosts=["HOST"], messaging="MSG"),
            ),
        ):
            out = backend_factory.iter_overlay_backends()
        assert len(out) == 1
        assert out[0].name == "foo"
        assert out[0].hosts == ("HOST",)
        assert out[0].host == "HOST"
        assert out[0].messaging == "MSG"
        assert out[0].ready_labels == ("ready",)
        assert out[0].exclude_labels == ("wip",)
        assert out[0].overlay is overlay

    def test_swallows_credential_errors_per_backend(self) -> None:
        overlay = _Overlay("foo", _Cfg())
        with (
            patch.object(backend_factory, "get_all_overlays", return_value={"foo": overlay}),
            patch.object(
                backend_factory,
                "get_backend_provider",
                return_value=_StubProvider(hosts=ImproperlyConfigured(), messaging=ValueError()),
            ),
        ):
            out = backend_factory.iter_overlay_backends()
        assert out[0].hosts == ()
        assert out[0].host is None
        assert out[0].messaging is None
