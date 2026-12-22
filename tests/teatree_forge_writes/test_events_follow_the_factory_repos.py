"""The factory's own repositories are in the default project set of the hooks, the catch-up and the replay."""

from functools import partial
from io import StringIO
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command

from teatree.backends.gitlab.api import ProjectInfo
from teatree.core.intake.replay_projects import tracked_issue_projects, tracked_projects
from teatree.forge_writes import bot_authored_repos
from teatree.loop.scanners.gitlab_replay import GitLabReplayScanner

pytestmark = pytest.mark.django_db


class FakeGitLab:
    def __init__(self) -> None:
        self.hook_reads: list[str] = []

    @staticmethod
    def resolve_project(path: str) -> ProjectInfo:
        return ProjectInfo(project_id=len(path), path_with_namespace=path, short_name=path, default_branch="main")

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, Any]]:
        _ = require_list
        if endpoint.endswith("/hooks"):
            self.hook_reads.append(endpoint)
        return []


class TestEventsFollowTheFactoryRepos:
    def test_the_default_sets_hold_both_factory_repositories_though_no_merge_request_there_is_followed(self) -> None:
        assert set(tracked_projects("gitlab")) == bot_authored_repos.bot_authored_slugs()
        assert set(tracked_issue_projects("gitlab")) == bot_authored_repos.bot_authored_slugs()

    def test_the_hooks_listing_and_the_catch_up_cover_them_with_no_project_named(self) -> None:
        fake, out = FakeGitLab(), StringIO()

        with patch("teatree.ops.management.commands.events.GitLabAPI", return_value=fake), pytest.raises(SystemExit):
            call_command("events", "hooks", "--list", stdout=out)

        assert len(fake.hook_reads) == len(bot_authored_repos.bot_authored_slugs())
        assert all(f"{slug}: RED no hook" in out.getvalue() for slug in bot_authored_repos.bot_authored_slugs())

        caught_up = StringIO()
        with patch("teatree.loop.scanners.gitlab_replay.GitLabAPI", return_value=fake):
            call_command("events", "catch-up", stdout=caught_up)

        assert all(
            f"{slug}: 0 new, 0 already received" in caught_up.getvalue()
            for slug in bot_authored_repos.bot_authored_slugs()
        )

    def test_the_replay_driver_lists_them_too(self) -> None:
        api = MagicMock()
        api.resolve_project.side_effect = FakeGitLab.resolve_project
        api.get_json_paginated.return_value = []

        GitLabReplayScanner(projects=partial(tracked_projects, "gitlab"), api=api).scan()

        assert {call.args[0] for call in api.resolve_project.call_args_list} == bot_authored_repos.bot_authored_slugs()
