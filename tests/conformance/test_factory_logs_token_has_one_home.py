"""The factory log history gets its Cloud Logging token from one route and its redaction from one entry point."""

import ast

import pytest

from tests.conformance._src_tree import (
    calling_sites,
    calls,
    defines,
    defining_sites,
    every_src_module,
    spelling_sites,
    spells,
)

_BROKER_CLIENT = "teatree/google_tokens/broker_client.py"
_SEARCH = "teatree/core/factory/log_search.py"
_SEARCH_PATHS = (_SEARCH, "teatree/core/management/commands/logs.py")
_OTHER_REDACTORS = ("scrub", "redact_secrets", "generic_findings", "personal_data_findings", "scan_for_publication")


@pytest.mark.parametrize(
    "text", ["logging.googleapis.com", "auth/logging.read", "FACTORY_LOGS_SERVICE_ACCOUNT", "factory-log-reader"]
)
def test_no_module_spells_the_logging_api_or_an_account_of_its_own(text: str) -> None:
    assert spelling_sites(text) == []


def test_the_broker_route_for_the_logs_token_is_spelled_once() -> None:
    assert spelling_sites("/tokens/factory-logs") == [_BROKER_CLIENT]


def test_the_log_history_is_built_in_one_place() -> None:
    assert calling_sites("get_log_history_source") == [_SEARCH]


@pytest.mark.parametrize(
    ("name", "home"),
    [
        ("scrub", "teatree/utils/command_redaction.py"),
        ("redact_for_local_display", "teatree/core/gates/privacy_gate.py"),
    ],
)
def test_each_redaction_function_is_defined_once(name: str, home: str) -> None:
    assert defining_sites(name) == [home]


def test_the_search_redacts_through_the_one_entry_point_and_no_other_redactor() -> None:
    assert _SEARCH in calling_sites("redact_for_local_display")
    other_redactors = {
        (path, name)
        for path, tree in every_src_module()
        if path in _SEARCH_PATHS
        for name in _OTHER_REDACTORS
        if calls(tree, name)
    }
    assert other_redactors == set()


def test_a_second_spelling_a_second_builder_and_a_second_definition_are_seen() -> None:
    assert spells(ast.parse('url = "https://logging.googleapis.com/v2"'), "logging.googleapis.com")
    assert not spells(ast.parse('url = "https://slack.com/api"'), "logging.googleapis.com")
    assert calls(ast.parse("FactoryLogsTokenSource(path)"), "FactoryLogsTokenSource")
    assert not calls(ast.parse("from x import FactoryLogsTokenSource"), "FactoryLogsTokenSource")
    assert defines(ast.parse("def scrub(text): ..."), "scrub")
    assert not defines(ast.parse("scrub = other"), "scrub")
    assert not defines(ast.parse("def route():\n    def scrub(text): ..."), "scrub")
