"""One destination for the forge-write routing and the create call: the factory's own repo."""

import os
from unittest.mock import patch

import pytest

from teatree.deployment_mode import MODE_SETTING
from teatree.smoke.smoke_ticket import file_issue, unfiled_reason
from tests._factory_label_forge_kit import FACTORY
from tests._project_audience_kit import OWNER, project_seen_by

pytestmark = pytest.mark.usefixtures("factory_scene")


class _Host:
    forge = "gitlab"

    def __init__(self) -> None:
        self.created_in: list[str] = []

    def create_issue(self, *, repo: str, **_: object) -> dict[str, str]:
        self.created_in.append(repo)
        return {"web_url": f"https://example.test/{repo}/-/issues/1"}


class TestSmokeFiling:
    @pytest.mark.django_db
    def test_the_forge_write_is_routed_to_the_factory_repo_the_issue_is_created_in(self) -> None:
        host = _Host()

        with patch("teatree.smoke.smoke_ticket.route_forge_write", side_effect=lambda **sent: sent["text"]) as routed:
            file_issue(host, "A title", "A body", ["a-label"])

        assert host.created_in == [FACTORY]
        assert {(call.kwargs["repo"], call.kwargs["target"]) for call in routed.call_args_list} == {(FACTORY, FACTORY)}


@pytest.mark.django_db
class TestAPersonalInstance:
    """Stealth hides the factory from other people, so the smoke files where the forge shows nobody else."""

    def test_files_its_smoke_in_a_repository_its_person_alone_sees(self) -> None:
        host = _Host()

        with (
            patch.dict(os.environ, {MODE_SETTING: "personal"}),
            project_seen_by(OWNER, project=FACTORY),
            patch("teatree.smoke.smoke_ticket.route_forge_write", side_effect=lambda **sent: sent["text"]),
        ):
            assert unfiled_reason() == ""
            assert file_issue(host, "A title", "A body", []) == f"https://example.test/{FACTORY}/-/issues/1"

        assert host.created_in == [FACTORY]

    def test_keeps_its_smoke_off_a_repository_someone_else_sees(self) -> None:
        host = _Host()

        with patch.dict(os.environ, {MODE_SETTING: "personal"}), project_seen_by(OWNER, "a-colleague", project=FACTORY):
            assert "stealth" in unfiled_reason()
            assert file_issue(host, "A title", "A body", []) == ""

        assert host.created_in == []
