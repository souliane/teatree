"""One compose project per environment, whether the host hooks or ``teatree`` resolve it."""

from unittest.mock import patch

import pytest

from hooks.scripts import container_visibility
from teatree.utils import host_os
from teatree.utils.compose_project import production_compose_project

_PROJECT_ENV = ("FACTORY_COMPOSE_PROJECT", "COMPOSE_PROJECT_NAME")


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param({}, "teatree", id="nothing_set"),
        pytest.param({"COMPOSE_PROJECT_NAME": "named"}, "named", id="compose_name"),
        pytest.param({"FACTORY_COMPOSE_PROJECT": "rolled"}, "rolled", id="teatree_project"),
        pytest.param({"FACTORY_COMPOSE_PROJECT": "rolled", "COMPOSE_PROJECT_NAME": "named"}, "rolled", id="both"),
        pytest.param({"FACTORY_COMPOSE_PROJECT": " ", "COMPOSE_PROJECT_NAME": "named"}, " ", id="whitespace"),
        pytest.param(
            {"FACTORY_COMPOSE_PROJECT": "", "COMPOSE_PROJECT_NAME": "named"}, "named", id="empty_wins_nothing"
        ),
        pytest.param({"FACTORY_COMPOSE_PROJECT": "", "COMPOSE_PROJECT_NAME": ""}, "teatree", id="both_empty"),
    ],
)
def test_both_resolvers_agree_on_the_host(monkeypatch: pytest.MonkeyPatch, env: dict, expected: str) -> None:
    for name in _PROJECT_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with patch.object(host_os, "running_in_a_container", return_value=False):
        answers = (container_visibility.production_compose_project(), production_compose_project())
    assert answers == (expected, expected)


def test_in_a_container_it_is_the_default_whatever_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A project variable set inside a container names another stack."""
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "repo-wt42")
    monkeypatch.setenv("FACTORY_COMPOSE_PROJECT", "rolled")
    with patch.object(host_os, "running_in_a_container", return_value=True):
        assert production_compose_project() == "teatree"
