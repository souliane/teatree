"""Stealth is every mode but a readable ``company``; in stealth no label, branch or marker names a factory."""

import re

import pytest

from teatree import visibility
from teatree.deployment_mode import MODE_SETTING
from tests.test_deployment_mode import deployed


@pytest.mark.parametrize(
    ("env", "on"),
    [
        pytest.param({}, False, id="company-unset"),
        pytest.param({MODE_SETTING: " "}, False, id="company-blank"),
        pytest.param({MODE_SETTING: "company"}, False, id="company"),
        pytest.param({MODE_SETTING: "personal"}, True, id="personal"),
        pytest.param({MODE_SETTING: "personl"}, True, id="unreadable-mode"),
    ],
)
def test_stealth_is_every_mode_but_a_readable_company(env: dict[str, str], *, on: bool) -> None:
    with deployed(env):
        assert visibility.stealth() is on


@pytest.mark.parametrize(("env", "prefix"), [({}, "factory/"), ({MODE_SETTING: "personal"}, "dev/")])
def test_the_mode_s_branch_namespace_is_ordinary_in_stealth(env: dict[str, str], prefix: str) -> None:
    with deployed(env):
        assert visibility.mode_branch_prefix() == prefix


@pytest.mark.parametrize(
    ("label", "env", "hidden"),
    [
        pytest.param(f"{visibility.LABEL_SCOPE}box", {MODE_SETTING: "personal"}, True, id="box-label-stealth"),
        pytest.param(visibility.SMOKE_LABEL.upper(), {MODE_SETTING: "personal"}, True, id="smoke-label-any-case"),
        pytest.param("backend", {MODE_SETTING: "personal"}, False, id="plain-label"),
        pytest.param(f"{visibility.LABEL_SCOPE}box", {}, False, id="box-label-company"),
    ],
)
def test_a_factory_label_is_hidden_only_in_stealth(label: str, env: dict[str, str], *, hidden: bool) -> None:
    with deployed(env):
        assert visibility.hidden_label(label) is hidden


@pytest.mark.parametrize(
    ("name", "env", "written"),
    [
        pytest.param("hygiene", {}, "t3-hygiene", id="tool-marker"),
        pytest.param("self-review", {}, "teatree-self-review", id="project-marker"),
        pytest.param("self-review", {MODE_SETTING: "personal"}, "self-review", id="stealth-bare"),
    ],
)
def test_a_hidden_marker_names_its_tool_only_outside_stealth(name: str, env: dict[str, str], written: str) -> None:
    with deployed(env):
        assert visibility.marker(name) == written


@pytest.mark.parametrize(("written", "read"), [("t3-hygiene", True), ("hygiene", True), ("teatree-hygiene", False)])
def test_a_marker_is_read_as_either_mode_writes_it_and_no_other_way(written: str, *, read: bool) -> None:
    assert bool(re.fullmatch(visibility.marker_pattern("hygiene"), written)) is read
