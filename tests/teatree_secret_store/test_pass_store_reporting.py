"""``pass_or_default`` says why it falls back: an absent entry or a store not ready yet, once per entry.

An entry the registry keeps on another kind of machine is not reported at all.
"""

import logging

import pytest

from teatree.secret_store import pass_store, secret_registry
from teatree.secret_store.factory_secrets import MOUNT_DIR_SETTING
from teatree.secret_store.pass_store import pass_or_default
from teatree.utils.secrets import NotReadyStore, use_store

LOGGER = "teatree.secret_store.pass_store"
DEPLOYED_ONLY = next(
    secret.label
    for secret in secret_registry.REGISTRY
    if secret.scope is secret_registry.Scope.DEPLOYED_VENUE and not secret.is_pattern
)


@pytest.fixture
def empty_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pass_store, "read_pass", lambda _entry: "")
    monkeypatch.setattr(pass_store, "secret_store_ready", lambda: True)
    monkeypatch.delenv(MOUNT_DIR_SETTING, raising=False)


def _reports(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == LOGGER]


def test_a_stored_value_is_returned_without_a_report(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(pass_store, "read_pass", lambda _entry: "value")

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert pass_or_default("dev/psql", "fallback") == "value"

    assert _reports(caplog) == []


@pytest.mark.usefixtures("empty_store")
def test_an_absent_entry_is_reported_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert pass_or_default("dev/psql", "fallback") == "fallback"
        assert pass_or_default("dev/psql", "fallback") == "fallback"

    assert _reports(caplog) == ["secret 'dev/psql' not found in the secret store — using the provided default"]


@pytest.mark.usefixtures("empty_store")
def test_each_absent_entry_is_reported_on_its_own(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        pass_or_default("dev/psql")
        pass_or_default("gitlab/webhook-token")

    assert len(_reports(caplog)) == 2


def test_a_store_not_ready_is_not_reported_as_absent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv(MOUNT_DIR_SETTING, raising=False)

    with use_store(NotReadyStore()), caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert pass_or_default("gitlab/webhook-token", "fallback") == "fallback"
        assert pass_or_default("gitlab/webhook-token", "fallback") == "fallback"

    assert _reports(caplog) == [
        "secret 'gitlab/webhook-token' cannot be read yet: the secret store is not ready — using the provided default"
    ]


@pytest.mark.usefixtures("empty_store")
def test_a_workstation_entry_is_not_reported_on_a_deployed_venue(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(MOUNT_DIR_SETTING, "/run/factory-secrets")

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert pass_or_default(secret_registry.CORE_SLACK_USER_TOKEN.label, "fallback") == "fallback"

    assert _reports(caplog) == []


@pytest.mark.usefixtures("empty_store")
def test_a_deployed_venue_entry_is_not_reported_on_a_workstation(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        pass_or_default(DEPLOYED_ONLY)

    assert _reports(caplog) == []


@pytest.mark.usefixtures("empty_store")
def test_an_every_venue_entry_is_reported_on_a_deployed_venue(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(MOUNT_DIR_SETTING, "/run/factory-secrets")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        pass_or_default(secret_registry.E2E_LOGIN.label)

    assert len(_reports(caplog)) == 1
