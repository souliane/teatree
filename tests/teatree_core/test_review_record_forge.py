import json
from collections.abc import Mapping
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.backend_protocols import PrOpenState, PrReview
from teatree.core.models import ConfigSetting, Mode, ModeOverride
from teatree.core.overlay_loader import get_all_overlays
from teatree.hooks import _repo_visibility
from teatree.types import RawAPIDict
from tests._publication_forge import publishing_to
from tests._second_opinion_kit import second_opinion_allows

_SHA = "a" * 40
_GITLAB_SLUG = "democorp/tooling/widgets"
_OVERLAY_TERM = "t3-teatree"
_FINDING_PATH = f"skills/{_OVERLAY_TERM}/SKILL.md"
_ADDRESS = "person" + "@" + "firm.tld"
_ADDRESS_FINDINGS = json.dumps(
    [{"severity": "nit", "kind": "nit", "summary": f"mail {_ADDRESS}", "file": _FINDING_PATH, "line": 2}]
)


class _Posts:
    posted: list[str]
    markers: list[str]

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        return "a-colleague"

    def current_user(self) -> str:
        return "the-owner"

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        _ = slug, pr_id
        return _SHA

    def find_pr_review(self, *, repo: str, pr_iid: int, marker: str) -> bool:
        _ = repo, pr_iid
        return marker in self.markers

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        _ = pr_url
        return PrOpenState.OPEN

    def list_review_threads(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = repo, pr_iid
        return []

    def get_pr_file_diffs(self, *, repo: str, pr_iid: int) -> Mapping[str, str | None]:
        _ = repo, pr_iid
        return {_FINDING_PATH: "@@ -1,0 +2,1 @@\n+changed\n"}

    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> RawAPIDict:
        self.markers.append(review.marker)
        self.posted.append("\n".join([review.body, *(f"{c.path}: {c.body}" for c in review.comments)]))
        return {"web_url": f"https://forge.test/{repo}/{pr_iid}#review-{len(self.posted)}"}


class _GitLabHost(_Posts, GitLabCodeHost):
    def __init__(self) -> None:
        super().__init__(client=MagicMock())
        self.posted = []
        self.markers = []


class TestRecordedFindingsAreScannedOnTheForgeTheyWerePostedTo(TestCase):
    @pytest.fixture(autouse=True)
    def _isolated_forge(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for env in ("T3_OVERLAY_NAME",):
            monkeypatch.delenv(env, raising=False)
        monkeypatch.setattr("teatree.hooks._repo_visibility.slug_visibility", lambda _slug: None)
        monkeypatch.setattr("teatree.core.self_forge_identities._configured_aliases", lambda _scope="": ("the-owner",))
        self.monkeypatch = monkeypatch
        Mode.objects.update_or_create(name="present", defaults={"entries": {}, "allowed_actions": ["*"]})
        ModeOverride.objects.set_override("present", reason="allow posture for this test")
        ConfigSetting.objects.set_value("send_proxy_allowlist", [_GITLAB_SLUG])
        declared = {"gitlab.com": [_GITLAB_SLUG]}
        monkeypatch.setattr(get_all_overlays()[_OVERLAY_TERM].config, "owned_repos", declared)

    def _private_repos(self, *entries: str) -> None:
        self.monkeypatch.setattr(
            _repo_visibility,
            "slug_visibility",
            lambda slug: "PRIVATE" if slug in entries else None,
        )

    def _record(self, host: _Posts, slug: str) -> dict[str, object]:
        with (
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host),
            publishing_to(host),
            second_opinion_allows(),
        ):
            return cast(
                "dict[str, object]",
                call_command(
                    "review",
                    "record",
                    "4476",
                    slug,
                    reviewed_sha=_SHA,
                    verdict="hold",
                    reviewer_identity="cold-reviewer",
                    findings_json=_ADDRESS_FINDINGS,
                ),
            )

    def test_a_private_gitlab_repo_posts_a_finding_the_public_scan_would_refuse(self) -> None:
        self._private_repos(f"gitlab.com/{_GITLAB_SLUG}")
        host = _GitLabHost()

        result = self._record(host, _GITLAB_SLUG)

        assert result["findings_published"] is True, result["findings_publish_note"]
        assert len(host.posted) == 1
        assert _ADDRESS in host.posted[0]

    def test_a_gitlab_repo_that_is_not_private_is_still_scanned(self) -> None:
        host = _GitLabHost()

        result = self._record(host, _GITLAB_SLUG)

        assert result["findings_published"] is False
        assert host.posted == []
        assert "generic:email" in str(result["findings_publish_note"])
