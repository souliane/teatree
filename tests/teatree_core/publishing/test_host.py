"""The code-host methods behind a publish: a PR or MR URL reaches the backend as written, the live text is read back."""

from types import SimpleNamespace
from unittest.mock import create_autospec, patch

import pytest

from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.backend_protocols import CodeHostBackend, PrMessage
from teatree.core.publishing.host import CodeHostPublishHost, build_publish_host
from teatree.core.publishing.publish import PublishKind, PublishRefusedError
from teatree.types import RawAPIDict

_GITHUB_PR = "https://github.com/souliane/teatree/pull/5973"
_GITLAB_MR = "https://gitlab.com/group/sub/proj/-/merge_requests/160"
_PRS = pytest.mark.parametrize("target", [_GITHUB_PR, _GITLAB_MR])


class _PrBackend(GitLabCodeHost):
    def __init__(self, *, title: str = "", body: str = "", error: str = "") -> None:
        self.url = ""
        self.title = title
        self.body = body
        self.error = error
        self.sent: list[tuple[str, str, str]] = []

    def update_pr_title(self, *, pr_url: str, title: str) -> RawAPIDict:
        self.sent.append(("title", pr_url, title))
        return {"error": self.error} if self.error else {"id": 7}

    def update_pr_body(self, *, pr_url: str, body: str) -> RawAPIDict:
        self.sent.append(("body", pr_url, body))
        return {"error": self.error} if self.error else {"id": 8}

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> RawAPIDict:
        self.sent.append(("comment", f"{repo}#{pr_iid}", body))
        return {"id": 9}

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return [{"id": 1, "body": "someone else"}, {"id": 9, "body": self.body}]

    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage | None:
        return PrMessage(title=self.title, body=self.body, url=self.url) if self.title else None


@_PRS
def test_a_title_and_a_body_reach_the_backend_through_the_url_as_written(target: str) -> None:
    backend = _PrBackend(title="Title")
    backend.url = target
    host = CodeHostPublishHost(backend)

    assert host.write(PublishKind.PR_TITLE, target, "feat(x): a title") == "7"
    assert host.write(PublishKind.PR_BODY, target, "the body") == "8"

    assert backend.sent == [("title", target, "feat(x): a title"), ("body", target, "the body")]


@_PRS
def test_a_comment_is_posted_on_the_pr_by_its_slug_and_number_and_read_back_by_its_handle(target: str) -> None:
    backend = _PrBackend(body="a plain note")
    host = CodeHostPublishHost(backend)

    handle = host.write(PublishKind.COMMENT, target, "a plain note")

    assert [(kind, text) for kind, _, text in backend.sent] == [("comment", "a plain note")]
    assert host.read_back(PublishKind.COMMENT, target, handle) == "a plain note"


@pytest.mark.parametrize("kind", [PublishKind.PR_TITLE, PublishKind.PR_BODY])
def test_a_code_host_that_cannot_rewrite_a_pr_is_refused(kind: PublishKind) -> None:
    backend: CodeHostBackend = create_autospec(CodeHostBackend, instance=True, spec_set=True)
    with pytest.raises(PublishRefusedError, match="cannot rewrite a PR title or body"):
        CodeHostPublishHost(backend).write(kind, _GITLAB_MR, "x")


def test_a_forge_error_on_the_write_is_surfaced() -> None:
    backend = _PrBackend(title="Title", error="Validation Failed")
    backend.url = _GITLAB_MR
    with pytest.raises(PublishRefusedError, match="refused the pr-title write"):
        CodeHostPublishHost(backend).write(PublishKind.PR_TITLE, _GITLAB_MR, "x")


@_PRS
def test_the_live_title_and_body_are_read_back(target: str) -> None:
    host = CodeHostPublishHost(_PrBackend(title="feat(x): a title", body="the body"))

    assert host.read_back(PublishKind.PR_TITLE, target, "7") == "feat(x): a title"
    assert host.read_back(PublishKind.PR_BODY, target, "8") == "the body"


def test_an_unreadable_pr_reads_back_as_nothing() -> None:
    assert CodeHostPublishHost(_PrBackend()).read_back(PublishKind.PR_TITLE, _GITLAB_MR, "7") is None


@pytest.mark.parametrize(
    ("default_forge", "target", "per_url"), [("gitlab", _GITHUB_PR, True), ("github", _GITHUB_PR, False)]
)
def test_a_target_on_another_forge_than_the_overlay_default_gets_its_own_forge_s_host(
    default_forge: str, target: str, *, per_url: bool
) -> None:
    default, own = SimpleNamespace(forge=default_forge), SimpleNamespace(forge="github")
    with (
        patch("teatree.core.publishing.host.owning_overlay_for_repo", return_value="example"),
        patch("teatree.core.publishing.host.code_host_from_overlay", return_value=default),
        patch("teatree.core.publishing.host.code_host_for_writing", return_value=own),
    ):
        built = build_publish_host(target)

    assert built.backend is (own if per_url else default)
