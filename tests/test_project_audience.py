"""A repository GitHub shows to the instance's person alone is exempt from stealth; any doubt keeps stealth on."""

import logging

import pytest

from teatree import visibility
from tests._github_factory_kit import (
    COLLABORATORS,
    GITHUB_FACTORY,
    OWNER,
    PERSONAL,
    Seen,
    declare_github_factory,
    repository_seen_by,
    two_forges,
)
from tests.test_deployment_mode import deployed

_ISSUE = f"https://github.com/{GITHUB_FACTORY}/issues/5"


@pytest.fixture(autouse=True)
def _github_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    declare_github_factory(monkeypatch)


@pytest.mark.parametrize("project", [GITHUB_FACTORY, _ISSUE])
def test_a_private_repository_whose_only_collaborator_is_the_token_s_own_login_is_exempt(project: str) -> None:
    with repository_seen_by(Seen(collaborators=(OWNER.lower(),))):
        assert visibility.stealth(project) is False
        assert visibility.hidden_label(visibility.SMOKE_LABEL, project) is False


@pytest.mark.parametrize(
    ("seen", "reason"),
    [
        pytest.param(Seen((OWNER, "a-colleague")), "a-colleague can see it", id="second-collaborator"),
        pytest.param(Seen(("someone-else",)), "someone-else can see it", id="someone-else-only"),
        pytest.param(Seen(private=False), "it is not private", id="public"),
        pytest.param(Seen(owner_type="Organization"), "an organization owns it", id="organization"),
        pytest.param(Seen(()), "no collaborator was read", id="none-read"),
        pytest.param(Seen(login=""), "names no login", id="no-login"),
    ],
)
def test_a_repository_shown_beyond_the_person_stays_stealthy_and_says_why(
    seen: Seen, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    with repository_seen_by(seen), caplog.at_level(logging.DEBUG):
        assert visibility.stealth(GITHUB_FACTORY) is True

    assert reason in caplog.text


def test_a_repository_github_does_not_answer_for_stays_stealthy(caplog: pytest.LogCaptureFixture) -> None:
    with repository_seen_by(Seen()) as fake, caplog.at_level(logging.DEBUG):
        del fake.rest[f"GET {COLLABORATORS}"]
        assert visibility.stealth(GITHUB_FACTORY) is True

    assert "could not be read" in caplog.text


def test_with_no_github_host_the_repository_stays_stealthy() -> None:
    with deployed(PERSONAL), two_forges(None, None):
        assert visibility.stealth(GITHUB_FACTORY) is True
