"""A repository the forge shows to the instance's person alone is exempt from stealth; any doubt keeps stealth on."""

import logging
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree import visibility
from teatree.backends.gitlab import project_audience
from teatree.config import get_effective_settings
from teatree.deployment_mode import MODE_SETTING
from teatree.ops.models import Operator
from tests._moved_suite import built_in_overlay
from tests._project_audience_kit import (
    OWNER,
    PROJECT,
    audience_routes,
    members_endpoint,
    project_endpoint,
    project_seen_by,
)
from tests.test_deployment_mode import deployed

PERSONAL = {MODE_SETTING: "personal"}
_LOGGER = project_audience.__name__


def test_a_private_project_whose_only_member_is_the_token_s_own_login_is_exempt() -> None:
    with deployed(PERSONAL), project_seen_by(OWNER.lower()):
        assert (visibility.stealth(PROJECT), visibility.hidden_label(visibility.SMOKE_LABEL, PROJECT)) == (False, False)


@pytest.mark.parametrize(
    ("visibility_", "groups", "reason"),
    [
        pytest.param("internal", (), "it is internal", id="internal"),
        pytest.param("public", (), "it is public", id="public"),
        pytest.param("private", ("a-team",), "a group shares it", id="shared-with-a-group"),
    ],
)
def test_a_project_shown_beyond_its_members_stays_stealthy_without_its_members_being_read(
    visibility_: str, groups: tuple[str, ...], reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    with deployed(PERSONAL), project_seen_by() as wire, caplog.at_level(logging.INFO):
        wire.routes |= audience_routes(OWNER, visibility=visibility_, groups=groups)
        assert visibility.stealth(PROJECT) is True
        assert visibility.hidden_label(visibility.SMOKE_LABEL, PROJECT) is True

    assert (reason in caplog.text, members_endpoint() in wire.paths) == (True, False)


@pytest.mark.parametrize(
    ("members", "failures", "reason"),
    [
        pytest.param((OWNER, "a-colleague"), None, "a-colleague can see it", id="second-member"),
        pytest.param(("someone-else",), None, "someone-else can see it", id="only-member-is-someone-else"),
        pytest.param((OWNER,), {members_endpoint(): 500}, "could not be read", id="read-error"),
        pytest.param((), None, "no member was read", id="no-member-read"),
    ],
)
def test_a_private_project_another_member_sees_or_whose_members_are_unread_stays_stealthy_and_says_why(
    members: tuple[str, ...], failures: dict[str, int] | None, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        deployed(PERSONAL),
        project_seen_by(*members, failures=failures),
        caplog.at_level(logging.INFO),
    ):
        assert visibility.stealth(PROJECT) is True
        assert visibility.hidden_label(visibility.SMOKE_LABEL, PROJECT) is True

    assert reason in caplog.text


@pytest.mark.parametrize(
    ("endpoint", "answer", "reason"),
    [
        pytest.param(
            project_endpoint(), {"visibility": "private"}, "group shares could not be read", id="no-group-shares"
        ),
        pytest.param(
            project_endpoint(),
            {"visibility": "private", "shared_with_groups": None},
            "group shares could not be read",
            id="group-shares-not-a-list",
        ),
        pytest.param(project_endpoint(), {"shared_with_groups": []}, "of unread visibility", id="no-visibility"),
        pytest.param(
            members_endpoint(), [{"username": OWNER}, {"id": 7}], "names no username", id="member-without-username"
        ),
    ],
)
def test_a_malformed_forge_answer_beside_the_person_alone_stays_stealthy_and_says_why(
    endpoint: str, answer: object, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    with deployed(PERSONAL), project_seen_by(OWNER) as wire, caplog.at_level(logging.INFO):
        wire.routes[endpoint] = answer
        assert visibility.stealth(PROJECT) is True

    assert reason in caplog.text


@pytest.mark.parametrize(
    ("token_login", "failures", "reason"),
    [
        pytest.param("", None, "names no login", id="token-names-no-login"),
        pytest.param(OWNER, {"user": 401}, "could not be read", id="token-login-unreadable"),
    ],
)
def test_a_token_that_cannot_name_its_own_login_reads_no_project_and_stays_stealthy(
    token_login: str, failures: dict[str, int] | None, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        deployed(PERSONAL),
        project_seen_by(OWNER, token_login=token_login, failures=failures) as wire,
        caplog.at_level(logging.DEBUG, logger=_LOGGER),
    ):
        assert visibility.stealth(PROJECT) is True

    assert (wire.paths, reason in caplog.text) == (["user"], True)


def test_an_instance_whose_code_host_is_not_gitlab_reads_nothing_stays_stealthy_and_says_so_below_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        deployed(PERSONAL),
        project_seen_by(OWNER) as wire,
        patch(f"{_LOGGER}.code_host_from_overlay", return_value=None),
        caplog.at_level(logging.DEBUG, logger=_LOGGER),
    ):
        assert [visibility.stealth(PROJECT) for _ in range(3)] == [True, True, True]

    logged = [(record.levelno, record.getMessage()) for record in caplog.records if record.name == _LOGGER]
    assert wire.paths == []
    assert (
        logged == [(logging.DEBUG, f"Stealth stays on for {PROJECT}: the instance's code host is not a GitLab one")] * 3
    )


def test_a_project_is_named_by_its_path_or_an_item_url_and_another_host_or_port_stays_stealthy() -> None:
    with deployed(PERSONAL), project_seen_by(OWNER) as wire:
        assert visibility.stealth(f"https://elsewhere.example/{PROJECT}") is True
        assert visibility.stealth(f"https://gitlab.example:8443/{PROJECT}/-/issues/5") is True
        assert visibility.stealth(f"https:///{PROJECT}/-/issues/5") is True
        assert wire.paths == []
        assert visibility.stealth(f"https://gitlab.example/{PROJECT}/-/issues/5") is False

    assert wire.paths == ["user", project_endpoint(), members_endpoint()]


def test_a_forge_on_its_own_port_lifts_stealth_there_only() -> None:
    with deployed(PERSONAL), project_seen_by(OWNER, site="https://gitlab.example:8443") as wire:
        assert visibility.stealth(f"https://gitlab.example/{PROJECT}/-/issues/5") is True
        assert wire.paths == []
        assert visibility.stealth(f"https://gitlab.example:8443/{PROJECT}/-/issues/5") is False


def test_a_stealthy_answer_is_kept_and_logged_once_and_an_exempt_one_is_read_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with deployed(PERSONAL), project_seen_by(OWNER, "a-colleague") as shared, caplog.at_level(logging.INFO):
        assert [visibility.stealth(PROJECT) for _ in range(3)] == [True, True, True]
    with deployed(PERSONAL), project_seen_by(OWNER) as alone:
        assert [visibility.stealth(PROJECT) for _ in range(3)] == [False, False, False]

    assert shared.paths == ["user", project_endpoint(), members_endpoint()]
    assert alone.paths == ["user", *[project_endpoint(), members_endpoint()] * 3]
    assert caplog.text.count("a-colleague can see it") == 1


def test_a_write_naming_no_repository_keeps_the_instance_wide_answer() -> None:
    with deployed(PERSONAL), project_seen_by(OWNER) as wire:
        assert (visibility.stealth(), visibility.hidden_label(visibility.SMOKE_LABEL)) == (True, True)

    assert wire.paths == []


def test_a_company_instance_never_asks_the_forge() -> None:
    with deployed({}), project_seen_by() as wire:
        wire.routes |= audience_routes("a-colleague", visibility="public")
        assert visibility.stealth(PROJECT) is False

    assert wire.paths == []


def test_with_no_reader_installed_every_repository_stays_stealthy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.visibility._seen_alone", None)

    with deployed(PERSONAL), project_seen_by(OWNER) as wire:
        assert visibility.stealth(PROJECT) is True

    assert wire.paths == []


class TestAPersonalInstanceWithASecondAdmin(TestCase):
    """The registry names every active admin as the owner's identity; only the token's own login is its person."""

    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle=OWNER.lower(), role="admin", slack_id="U0OWNER", holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="a-second-admin", role="admin", slack_id="U0SECOND")
        self.enterContext(deployed(PERSONAL))
        self.enterContext(built_in_overlay())

    def test_a_project_the_second_admin_also_sees_stays_stealthy(self) -> None:
        assert get_effective_settings().user_identity_aliases == [OWNER.lower(), "a-second-admin"]

        with project_seen_by(OWNER, "a-second-admin"), self.assertLogs(_LOGGER, logging.INFO) as logged:
            assert visibility.stealth(PROJECT) is True

        assert "a-second-admin can see it" in "\n".join(logged.output)

    def test_a_project_its_person_alone_sees_is_exempt(self) -> None:
        with project_seen_by(OWNER):
            assert visibility.stealth(PROJECT) is False
