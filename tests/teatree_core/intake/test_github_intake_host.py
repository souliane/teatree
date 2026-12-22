"""Intake on a GitHub overlay with no bot token lists with the identity ladder's reading pick, asked once per tick."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.intake.github_intake_host import intake_github_host


@pytest.mark.parametrize(
    ("code_host", "bot_token", "slugs", "picked", "asked_for"),
    [
        ("github", "", ("example-owner/example-repo",), "person-token", "example-owner/example-repo"),
        ("github", "", ("example-owner/example-repo",), "", "example-owner/example-repo"),
        ("github", "bot-token", ("example-owner/example-repo",), "person-token", ""),
        ("gitlab", "", ("example-group/example-project",), "person-token", ""),
        ("", "", ("example-owner/example-repo",), "person-token", ""),
        ("github", "", (), "person-token", ""),
    ],
    ids=["person-lists", "ladder-refuses", "bot-host-serves", "gitlab-overlay", "unpinned", "no-repository"],
)
def test_intake_on_github_with_no_bot_token_lists_with_the_ladder_s_reading_pick(
    code_host: str, bot_token: str, slugs: tuple[str, ...], picked: str, asked_for: str
) -> None:
    config = SimpleNamespace(
        code_host=code_host, get_github_token=lambda: bot_token, github_project_owner="", github_project_number=0
    )
    overlay = SimpleNamespace(config=config)
    asked: list[tuple[str, str, str]] = []

    def remote_token(remote: str, forge: str, action: str) -> str:
        asked.append((remote, forge, action))
        return picked

    provider = MagicMock()
    provider.build_github_host.side_effect = lambda *, token, board=None: token
    with (
        patch("teatree.core.intake.github_intake_host.owned_repo_slugs", return_value=slugs),
        patch(
            "teatree.core.forge_host_factory.get_all_overlays",
            return_value={"x": SimpleNamespace(remote_token=remote_token)},
        ),
        patch("teatree.core.forge_host_factory.get_backend_provider", return_value=provider),
    ):
        host = intake_github_host(overlay)

    assert host == ((picked or None) if asked_for else None)
    assert asked == ([(f"https://github.com/{asked_for}", "github", "read")] if asked_for else [])
