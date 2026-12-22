"""The GitLab-events pull gets its Pub/Sub token from one source, built in one place, over all of ``src/``."""

import ast

import pytest

from tests.conformance._src_tree import calling_sites, calls, spelling_sites, spells

_PUBSUB = "teatree/backends/pubsub.py"
_BROKER_CLIENT = "teatree/google_tokens/broker_client.py"


@pytest.mark.parametrize(
    "text",
    ["service-accounts/default/token", "factory-gitlab-events", "FACTORY_GITLAB_EVENTS_SERVICE_ACCOUNT", "auth/pubsub"],
)
def test_no_module_spells_a_service_account_token_of_its_own(text: str) -> None:
    assert spelling_sites(text) == []


def test_the_pubsub_api_is_spelled_only_by_the_pull_client() -> None:
    assert spelling_sites("pubsub.googleapis.com") == [_PUBSUB]


def test_the_broker_route_for_the_events_token_is_spelled_once() -> None:
    assert spelling_sites("/tokens/gitlab-events") == [_BROKER_CLIENT]


@pytest.mark.parametrize(
    ("name", "home"),
    [
        ("PubsubSubscription", "teatree/loop/scanners/gitlab_events.py"),
        ("GitLabEventsTokenSource", "teatree/seam_default/config.py"),
        ("get_pubsub_token_source", "teatree/loop/global_scanner_factories.py"),
    ],
)
def test_the_token_source_and_the_client_are_built_in_one_place(name: str, home: str) -> None:
    assert calling_sites(name) == [home]


def test_a_second_spelling_and_a_second_builder_are_seen() -> None:
    assert spells(ast.parse('url = "https://pubsub.googleapis.com/v1"'), "pubsub.googleapis.com")
    assert not spells(ast.parse('url = "https://slack.com/api"'), "pubsub.googleapis.com")
    assert calls(ast.parse("overlay.config.get_pubsub_token_source()"), "get_pubsub_token_source")
    assert calls(ast.parse("PubsubSubscription(path)"), "PubsubSubscription")
    assert not calls(ast.parse("from teatree.backends.pubsub import PubsubSubscription"), "PubsubSubscription")
