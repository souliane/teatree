"""The worker tick's neutral environment, with only GitLab's HTTP API and the secret store faked.

No overlay is pinned, no GITLAB_TOKEN is exported and the cwd belongs to no checkout, which is what a worker's loop tick
sees; a shell in the repository resolves the default overlay from its cwd and hides the bug these fakes exist to catch.
"""

import os
from collections.abc import Iterator
from contextlib import ExitStack, chdir, contextmanager
from dataclasses import dataclass, field
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from teatree.core.overlay_loader import get_all_overlays
from tests._fake_gitlab_merge_request import HEAD
from tests._memory_secret_store import store_holding

OWNER_TOKEN = "fake-owner-pat"
BOT_TOKEN = "fake-bot-pat"
ENV_TOKEN = "fake-env-pat"
FACTORY_SLUGS = (
    "example-group/tooling/example-factory",
    "example-group/tooling/billingapi",
)
FOREIGN_SLUG = "some-org/some-repo"


@dataclass
class GitLabPipelines:
    head_pipeline_status: str
    tokens_sent: list[str] = field(default_factory=list)

    def get(self, url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        assert "/merge_requests/" in url, f"unexpected GitLab read {url}"
        self.tokens_sent.append(headers["PRIVATE-TOKEN"])
        body: object = {"sha": HEAD}
        if url.endswith("/pipelines"):
            body = [{"sha": HEAD, "status": self.head_pipeline_status}]
        elif "/diffs" in url:
            body = [{"old_path": "src/teatree/ops/feature.py", "new_path": "src/teatree/ops/feature.py"}]
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))


@contextmanager
def worker_tick(head_pipeline_status: str = "success") -> Iterator[GitLabPipelines]:
    assert set(get_all_overlays()) == {"t3-teatree"}, "the worker image registers the default overlay alone"
    entries = {"gitlab/pat": OWNER_TOKEN, "gitlab/pat-factory-bot": BOT_TOKEN}
    gitlab = GitLabPipelines(head_pipeline_status)
    with ExitStack() as stack:
        neutral_cwd = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ))
        for name in ("T3_OVERLAY_NAME", "GITLAB_TOKEN"):
            os.environ.pop(name, None)
        stack.enter_context(chdir(neutral_cwd))
        stack.enter_context(store_holding(entries))
        stack.enter_context(patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(gitlab.get)))
        yield gitlab
