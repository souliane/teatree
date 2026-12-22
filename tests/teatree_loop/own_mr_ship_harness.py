"""The ship loop's own-merge-request scan over a GitLab host whose author listing filters as the API does."""

from collections.abc import Callable
from unittest.mock import MagicMock, patch

from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.backend_factory import OverlayBackends
from teatree.loop.domain_ship_jobs import _ship_jobs_for_overlay
from teatree.loop.scanners import MyPrsScanner
from teatree.loop.scanners.my_prs_ci import BoundedCiEnricher
from teatree.loop.scanners.own_mr_ci_facts import RedPipelineFacts
from tests._own_merge_request_scope import OWNER_LOGIN

SLUG = "acme/widgets"
OWNER = OWNER_LOGIN
BOT = "acme-bot"
MR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/7"
HEAD_ONE = "a" * 40
HEAD_TWO = "b" * 40
HEAD_THREE = "c" * 40
HEAD_FOUR = "d" * 40


def merge_request(*, author: str, sha: str, merge_fields: dict[str, object] | None = None) -> dict[str, object]:
    return {
        "iid": 7,
        "source_project_id": 1,
        "target_project_id": 1,
        "title": "Change the widget",
        "web_url": MR_URL,
        "sha": sha,
        "author": {"username": author},
        "user_notes_count": 0,
        **(merge_fields or {}),
    }


class Forge(GitLabCodeHost):
    """A real GitLab host class whose author listing filters the way the API does."""

    def __init__(self, open_merge_requests: list[dict[str, object]]) -> None:
        super().__init__(token="x", base_url="https://gitlab.com/api/v4")
        self.open_merge_requests = open_merge_requests

    def current_user(self) -> str:
        return OWNER

    def list_my_prs(
        self, *, author: str, updated_after: str | None = None, enrich: bool = True
    ) -> list[dict[str, object]]:
        _ = (updated_after, enrich)
        return [mr for mr in self.open_merge_requests if mr["author"] == {"username": author}]


class Facts:
    def __init__(self, facts: RedPipelineFacts) -> None:
        self.facts = facts
        self.reads: list[tuple[str, str]] = []

    def read(self, *, url: str, head_sha: str) -> RedPipelineFacts:
        self.reads.append((url, head_sha))
        return self.facts


RED_FACTS = RedPipelineFacts(
    pipeline_id="4711",
    failed_jobs=("9001 backend-tests",),
    failed_tests=("tests.widgets::test_renders",),
    target_branch="main",
    target_pipeline="success",
    error_line="AssertionError: the widget is blank",
)


def ship_scanner(forge: Forge, *, verdict: Callable[[str], str], facts: Facts) -> MyPrsScanner:
    overlay = MagicMock()
    overlay.config.get_review_broadcast_channels.return_value = []
    overlay.get_followup_repos.return_value = []
    overlay.get_workspace_repos.return_value = []
    backend = OverlayBackends(name="t3-teatree", hosts=(forge,), overlay=overlay, identities=(OWNER,))
    with patch("teatree.loop.domain_ship_jobs.owned_repo_slugs", return_value=(SLUG,)):
        jobs = _ship_jobs_for_overlay(backend, all_backends=(backend,))
    scanner = next(job.scanner for job in jobs if isinstance(job.scanner, MyPrsScanner))
    scanner.ci_enricher = BoundedCiEnricher(resolve=verdict)
    scanner.red_facts_reader = facts
    scanner.inventory_writer = None
    scanner.inventory_invalidator = None
    return scanner
