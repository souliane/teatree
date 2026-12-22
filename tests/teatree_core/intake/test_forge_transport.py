"""transport_for: webhook only for a fresh delivery counted for exactly that event type and repository."""

import ast
import dataclasses
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from teatree.config import UserSettings
from teatree.core.intake.forge_transport import Transport, transport_for
from teatree.core.managers_inbound import REPLAY_WINDOW
from teatree.core.models import ForgeIngestCounter

_SRC = Path(__file__).resolve().parents[3] / "src" / "teatree"
NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
REPO = "gitlab:101"
EVENT = "push"


class TransportTestCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("django.utils.timezone.now", return_value=NOW))

    def deliver(self, *, repo_key: str = REPO, event_name: str = EVENT, at: datetime = NOW) -> None:
        ForgeIngestCounter.objects.add(window_start=at, kind=f"{repo_key}:{event_name}", count=1)

    def transport(self, repo_key: str = REPO, event_name: str = EVENT) -> Transport:
        return transport_for(repo_key, event_name)


class TestTransportMembers(TestCase):
    def test_there_are_exactly_two_transports(self) -> None:
        assert {transport.value for transport in Transport} == {"polling", "webhook"}

    def test_transport_for_is_the_only_function_that_answers_a_transport(self) -> None:
        answering = [
            f"{path.relative_to(_SRC).as_posix()}:{node.name}"
            for path in sorted(_SRC.rglob("*.py"))
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and isinstance(node.returns, ast.Name)
            and node.returns.id == "Transport"
        ]

        assert answering == ["core/intake/forge_transport.py:transport_for"]

    def test_no_setting_loop_or_mode_names_a_transport(self) -> None:
        defaults = tomllib.loads((_SRC / "config" / "defaults.toml").read_text(encoding="utf-8"))
        names = [*dataclasses.fields(UserSettings), *defaults["loops"], *defaults["modes"]]
        names = [getattr(name, "name", name) for name in names]

        assert [name for name in names if any(word in name for word in ("transport", "webhook", "polling"))] == []


class TestEvidenceDecidesTheTransport(TransportTestCase):
    def test_no_evidence_means_polling(self) -> None:
        assert self.transport() is Transport.POLLING

    def test_a_fresh_delivery_of_that_event_type_means_webhook(self) -> None:
        self.deliver()

        assert self.transport() is Transport.WEBHOOK

    def test_evidence_for_another_event_type_or_repository_does_not_silence_polling(self) -> None:
        self.deliver(event_name="issue")
        self.deliver(repo_key="gitlab:202")

        assert self.transport() is Transport.POLLING

    def test_a_fresh_delivery_proves_the_webhook_of_either_forge_and_of_no_other(self) -> None:
        for repo_key, proven in (("github:101", Transport.WEBHOOK), ("bitbucket:101", Transport.POLLING)):
            with self.subTest(repo_key=repo_key):
                self.deliver(repo_key=repo_key)

                assert self.transport(repo_key=repo_key) is proven

    def test_an_empty_repository_or_event_is_polling(self) -> None:
        self.deliver()

        assert self.transport(repo_key="") is Transport.POLLING
        assert self.transport(event_name="") is Transport.POLLING


class TestEvidenceExpiresWithTheWindow(TransportTestCase):
    def test_a_delivery_older_than_the_window_is_not_evidence(self) -> None:
        self.deliver(at=NOW - REPLAY_WINDOW - timedelta(seconds=1))

        assert self.transport() is Transport.POLLING

    def test_the_window_edge_is_inclusive(self) -> None:
        self.deliver(at=NOW - REPLAY_WINDOW)

        assert self.transport() is Transport.WEBHOOK

    def test_evidence_expires_when_its_window_leaves_the_replay_window(self) -> None:
        self.deliver(at=NOW - REPLAY_WINDOW + timedelta(hours=1))
        assert self.transport() is Transport.WEBHOOK

        with patch("django.utils.timezone.now", return_value=NOW + timedelta(hours=1, seconds=1)):
            assert self.transport() is Transport.POLLING
