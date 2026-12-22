"""Forge responses for tests that publish a checkout as an open merge request."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

import pytest

from teatree.core.merge import ci_rollup
from teatree.core.overlay_loader import get_overlay
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict
from teatree.utils import git
from tests._fake_gitlab_merge_request import FakeMergeRequest
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab

SELF_MANAGED_SERVER = "https://gitlab.example.test/api/v4"


def on_server(server: str) -> AbstractContextManager[object]:
    return patch.object(get_overlay(FACTORY_OVERLAY).config, "gitlab_url", server)


def _holding_a_token(resolve: Callable[..., ForgeTokenResolution]) -> Callable[..., ForgeTokenResolution]:
    def owner(slug: str, *, forge: str, credential: str) -> ForgeTokenResolution:
        found = resolve(slug, forge=forge, credential=credential)
        if not found.overlay_name or found.state is ForgeTokenState.TOKEN:
            return found
        return replace(found, state=ForgeTokenState.TOKEN, token="published-request-reader")

    return owner


class PublishedE2eRequests(GitLabApiStub):
    def __init__(self) -> None:
        super().__init__()
        self.requests: dict[str, FakeMergeRequest] = {}

    def publish(self, request: FakeMergeRequest) -> None:
        self.requests[f"projects/{quote(request.slug, safe='')}/merge_requests/{request.iid}"] = request

    def publish_checkout(self, url: str, checkout: str, *, branch: str = "feature") -> None:
        head = git.head_sha(repo=checkout)
        paths = git.changed_files(repo=checkout, head=head)
        deleted = set(git.changed_files(repo=checkout, head=head, deleted_only=True))
        self.publish(
            FakeMergeRequest(
                url,
                head=head,
                source_branch=branch,
                diffs=[{"new_path": path, "old_path": path, "deleted_file": path in deleted} for path in paths],
            )
        )

    def resolve_project(self, repo: str) -> object:
        return SimpleNamespace(project_id=quote(repo, safe=""), full_path=repo)

    def get_json(self, endpoint: str) -> object:
        request = self.requests.get(endpoint)
        return {} if request is None else request.detail()

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[RawAPIDict]:
        del require_list
        route = endpoint.partition("?")[0]
        request = self.requests.get(route.removesuffix("/diffs"))
        return [] if request is None else request.changes()

    @contextmanager
    def serving(self) -> Iterator[object]:
        reader = _holding_a_token(ci_rollup.resolve_slug_token)
        with patch.object(ci_rollup, "resolve_slug_token", reader), patch_gitlab(self) as built:
            yield built


_PUBLISHER: ContextVar[PublishedE2eRequests | None] = ContextVar("published_e2e_requests", default=None)


@contextmanager
def serving_e2e_requests() -> Iterator[PublishedE2eRequests]:
    forge = PublishedE2eRequests()
    token = _PUBLISHER.set(forge)
    try:
        with forge.serving():
            yield forge
    finally:
        _PUBLISHER.reset(token)


def publish_e2e_checkout(url: str, checkout: str, *, branch: str = "feature") -> None:
    if (forge := _PUBLISHER.get()) is not None:
        forge.publish_checkout(url, checkout, branch=branch)


@pytest.fixture
def published_e2e_requests() -> Iterator[PublishedE2eRequests]:
    with serving_e2e_requests() as forge:
        yield forge
