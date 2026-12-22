"""The ticket-branch namespace: the instance's declared one in every mode, the mode's when none, never a guess."""

from pathlib import Path

import pytest

from teatree.config.branch_namespace import branch_prefix, ticket_dir_for
from teatree.config.repos_row import DeclaredReposUnreadableError
from teatree.deployment_mode import MODE_SETTING
from tests._declared_repos import pin_row, row_of
from tests.test_deployment_mode import deployed


@pytest.mark.parametrize(("env", "prefix"), [({}, "factory/"), ({MODE_SETTING: "personal"}, "dev/")])
def test_with_none_declared_the_namespace_is_the_mode_s(env: dict[str, str], prefix: str) -> None:
    with deployed(env):
        assert branch_prefix() == prefix


@pytest.mark.parametrize("env", [{}, {MODE_SETTING: "personal"}], ids=["company", "personal"])
def test_the_instance_s_declared_branch_namespace_holds_in_every_mode(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    pin_row(monkeypatch, row_of(branch_prefix="work/"))
    with deployed(env):
        assert branch_prefix() == "work/"


def test_a_declaration_that_cannot_be_read_names_no_branch_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(monkeypatch, None, readable=False)
    with deployed({MODE_SETTING: "personal"}), pytest.raises(DeclaredReposUnreadableError):
        branch_prefix()


def test_a_checkout_of_a_declared_namespace_branch_sits_in_the_ticket_s_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pin_row(monkeypatch, row_of(branch_prefix="factory/"))
    with deployed({MODE_SETTING: "personal"}):
        assert ticket_dir_for(Path("/ws"), "factory/42-fix-x") == Path("/ws/42-fix-x")
        assert ticket_dir_for(Path("/ws"), "dev/42-fix-x") == Path("/ws/dev/42-fix-x")
