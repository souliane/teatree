import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.utils import secrets
from teatree.utils.secrets import (
    SecretNotFoundError,
    SecretStoreError,
    pass_entry_names,
    read_pass,
    read_pass_required,
    remove_pass,
    secret_writable,
    secret_write_refusal,
    use_store,
    write_pass,
)
from tests.secret_memory_store import MemoryStore


def _no_pass_process(case: TestCase) -> None:
    """A tripwire: a `pass` program first on PATH leaves a mark if anything starts it; the test fails on a mark."""
    directory = Path(tempfile.mkdtemp())
    mark = directory / "pass-was-started"
    program = directory / "pass"
    program.write_text(f"#!/bin/sh\ntouch {mark}\nexit 1\n", encoding="utf-8")
    program.chmod(0o755)
    environment = patch.dict(os.environ, {"PATH": f"{directory}{os.pathsep}{os.environ.get('PATH', '')}"})
    environment.start()
    case.addCleanup(environment.stop)

    def nothing_started() -> None:
        assert not mark.exists(), "the pass program was started"

    case.addCleanup(nothing_started)


FACADE_CALLS: dict[str, Callable[[], object]] = {
    "read_pass": lambda: read_pass("t3/test/a"),
    "write_pass": lambda: write_pass("t3/test/a", "v1"),
    "remove_pass": lambda: remove_pass("t3/test/a"),
    "pass_entry_names": lambda: pass_entry_names("t3/test"),
}


class _Resolver:
    """An overlay resolver that holds every name under ``factory/`` and writes those it is told it may."""

    def __init__(self) -> None:
        self.rows = MemoryStore()
        self.rows.entries["factory/token"] = "from-the-overlay"
        self.writable_names: set[str] = set()

    def homes(self, name: str) -> bool:
        return name.startswith("factory")

    def reveal(self, name: str) -> str | None:
        return self.rows.read(name)

    def store(self, name: str, value: str) -> None:
        self.rows.write(name, value)

    def write_refusal(self, name: str) -> str:
        return "" if name in self.writable_names else f"{name} is kept as it is"

    def forget(self, name: str) -> bool:
        return self.rows.remove(name)

    def names_under(self, prefix: str) -> frozenset[str]:
        return self.rows.names(prefix)


class _FacadeCase(TestCase):
    """The facade with no store installed in code: it resolves the overlay's store, as a running factory does."""

    def setUp(self) -> None:
        _no_pass_process(self)
        self.enterContext(use_store(None))

    def _offer(self, offer: Callable[[], object] | None) -> None:
        self.enterContext(patch.object(secrets._store_slot, "overlay_offer", offer))


class TestTheOverlayResolverHoldsTheNames(_FacadeCase):
    def setUp(self) -> None:
        super().setUp()
        self.resolver = _Resolver()
        self._offer(lambda: self.resolver)

    def test_a_name_the_resolver_holds_is_read_written_listed_and_removed_there(self) -> None:
        assert read_pass("factory/token") == "from-the-overlay"
        assert write_pass("factory/other", "v2") is True
        assert pass_entry_names("factory") == frozenset({"token", "other"})
        assert remove_pass("factory/other") is True
        assert self.resolver.rows.entries == {"factory/token": "from-the-overlay"}

    def test_any_other_name_reads_as_absent_and_a_write_or_removal_is_refused(self) -> None:
        assert read_pass("t3/test/a") == ""
        assert pass_entry_names("t3/test") == frozenset()
        for call in (lambda: write_pass("t3/test/a", "v1"), lambda: remove_pass("t3/test/a")):
            with pytest.raises(SecretStoreError, match="no overlay secret store holds this name"):
                call()
        assert "t3/test/a" not in self.resolver.rows.entries

    def test_a_missing_required_secret_names_the_store_and_its_remedy(self) -> None:
        with pytest.raises(SecretNotFoundError, match=r"the overlay secret store .*secrets set t3/test/a"):
            read_pass_required("t3/test/a")


class TestWithNoOverlayStoreNothingIsKept(_FacadeCase):
    def test_every_name_is_absent_and_nothing_is_written(self) -> None:
        self._offer(lambda: None)
        assert read_pass("factory/token") == ""
        assert pass_entry_names("factory") == frozenset()
        assert secret_writable("factory/token") is False
        with pytest.raises(SecretStoreError, match="no overlay secret store holds this name"):
            write_pass("factory/token", "v1")


class TestSecretWritable(_FacadeCase):
    def test_a_name_is_writable_only_when_the_resolver_would_store_it_now(self) -> None:
        resolver = _Resolver()
        resolver.writable_names.add("factory/consent")
        self._offer(lambda: resolver)

        assert secret_writable("factory/consent") is True
        assert secret_writable("factory/token") is False
        assert secret_write_refusal("factory/token") == "factory/token is kept as it is"
        assert "no overlay secret store holds this name" in secret_write_refusal("t3/test/a")

    def test_nothing_is_writable_before_the_registry_is_ready(self) -> None:
        resolver = _Resolver()
        resolver.writable_names.add("factory/consent")
        self._offer(lambda: resolver)

        with patch("django.apps.apps.models_ready", new=False), use_store(None):
            assert secret_writable("factory/consent") is False

    def test_a_store_installed_in_code_is_writable(self) -> None:
        with use_store(MemoryStore()):
            assert secret_writable("t3/test/a") is True


class TestNothingIsReadBeforeTheRegistryIsReady(_FacadeCase):
    def test_a_read_is_not_available_and_a_write_or_removal_is_refused(self) -> None:
        with patch("django.apps.apps.models_ready", new=False), use_store(None):
            assert read_pass("factory/token") == ""
            assert pass_entry_names("factory") == frozenset()
            with pytest.raises(SecretNotFoundError):
                read_pass_required("factory/token")
            for call in (lambda: write_pass("factory/token", "v"), lambda: remove_pass("factory/token")):
                with pytest.raises(SecretStoreError, match="app registry"):
                    call()

    def test_the_answer_before_ready_is_not_kept_for_after(self) -> None:
        resolver = _Resolver()
        self._offer(lambda: resolver)
        with patch("django.apps.apps.models_ready", new=False):
            assert read_pass("factory/token") == ""
        assert read_pass("factory/token") == "from-the-overlay"

    def test_while_the_overlays_cannot_be_asked_a_read_is_not_available(self) -> None:
        for case, offer in {"during_discovery": lambda: secrets.NOT_READY, "no_offer_registered": None}.items():
            with self.subTest(case=case), patch.object(secrets._store_slot, "overlay_offer", offer):
                assert read_pass("factory/token") == ""
                with pytest.raises(SecretStoreError, match="app registry"):
                    write_pass("factory/token", "v")


class TestAnUnreadableRegistryNeverReadsAnotherStore(_FacadeCase):
    def test_every_call_refuses(self) -> None:
        def unreadable() -> None:
            msg = "overlay settings are broken"
            raise ImproperlyConfigured(msg)

        self._offer(unreadable)
        for name, call in FACADE_CALLS.items():
            with self.subTest(call=name), pytest.raises(SecretStoreError, match="overlay registry is unreadable"):
                call()


class TestAnInstalledStoreWins(TestCase):
    def test_an_installed_store_answers_instead_of_the_overlay(self) -> None:
        installed = MemoryStore()
        installed.entries["t3/test/a"] = "installed"
        with use_store(installed):
            assert read_pass("t3/test/a") == "installed"
