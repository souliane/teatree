"""An instance whose factory repository is on GitHub while its default code host stays on GitLab."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import patch

import pytest

from teatree.backends.github import GitHubCodeHost
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.backend_registry import get_backend_provider
from teatree.deployment_mode import MODE_SETTING
from tests._declared_repos import declare, entry
from tests._followup_forge_kit import declare_setting
from tests._github_api_fake import TOKEN, FakeGitHub
from tests.test_deployment_mode import deployed

GITHUB_OWNER = "acme-gh"
GITHUB_FACTORY = f"{GITHUB_OWNER}/factory"
GITHUB_FACTORY_NAME = "factory"
OWNED_REPOS = {"github.com": [GITHUB_OWNER], "gitlab.com": ["example-group"]}
PERSONAL = {MODE_SETTING: "personal"}
OWNER = "The-Owner"
REPOSITORY = f"/repos/{GITHUB_FACTORY}"
COLLABORATORS = f"{REPOSITORY}/collaborators?affiliation=all&per_page=100"


def declare_github_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """The factory repository's row, named the instance's own, inside the owned scope declared on github.com."""
    declare(monkeypatch, [entry(GITHUB_FACTORY_NAME, GITHUB_FACTORY, forge="github")], factory_repo=GITHUB_FACTORY_NAME)
    declare_setting(monkeypatch, "OWNED_REPOS", OWNED_REPOS)


@contextmanager
def two_forges(gitlab: CodeHostBackend | None, github: CodeHostBackend | None) -> Iterator[None]:
    """The hosts an overlay holding these tokens resolves, GitLab first; its default host is the first of them."""
    provider = get_backend_provider()
    hosts = [host for host in (gitlab, github) if host is not None]
    with (
        patch("teatree.core.backend_factory.code_host_from_overlay", return_value=next(iter(hosts), None)),
        patch.object(provider, "get_code_hosts", return_value=hosts),
    ):
        yield


@dataclass(frozen=True, slots=True)
class Seen:
    collaborators: tuple[str, ...] = (OWNER,)
    private: bool = True
    owner_type: str = "User"
    login: str = OWNER


@contextmanager
def repository_seen_by(seen: Seen) -> Iterator[FakeGitHub]:
    """A personal instance whose GitHub token signs in as *seen*'s login, reading the factory repository's audience."""
    fake = FakeGitHub()
    fake.answer("GET", "/user", {"login": seen.login})
    fake.answer("GET", REPOSITORY, {"private": seen.private, "owner": {"login": "acme-gh", "type": seen.owner_type}})
    fake.answer("GET", COLLABORATORS, [{"login": collaborator} for collaborator in seen.collaborators])
    with deployed(PERSONAL), fake.serving(), two_forges(None, GitHubCodeHost(token=TOKEN)):
        yield fake
