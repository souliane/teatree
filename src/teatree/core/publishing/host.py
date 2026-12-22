"""The code-host methods behind each publish kind."""

from urllib.parse import urlparse

from teatree.core.backend_factory import code_host_from_overlay
from teatree.core.backend_protocols import CodeHostBackend, PrTextWriter
from teatree.core.forge_host_factory import code_host_for_writing
from teatree.core.issue_description import write_issue_description
from teatree.core.issue_writes.issue_candidate_selection import description_of
from teatree.core.overlays.repo_ownership import owning_overlay_for_repo
from teatree.core.pr_message import PrMessage, confirms_pr_url
from teatree.core.publishing.publish import PublishKind, PublishRefusedError
from teatree.core.send_proxy import forge_from_url
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url, slug_from_issue_or_pr_url


def build_publish_host(target: str) -> "CodeHostPublishHost":
    """The owning overlay's code host, or the host of *target*'s own forge when the overlay's default is another one."""
    forge = forge_from_url(target)
    repo = slug_from_issue_or_pr_url(urlparse(target).path)
    overlay = owning_overlay_for_repo(repo, forge=forge) if repo else ""
    backend = code_host_from_overlay(overlay or None)
    if backend is None or (forge and backend.forge != forge):
        backend = code_host_for_writing(target, overlay)
    if backend is None:
        msg = f"no code host is configured for {target}"
        raise PublishRefusedError(msg)
    return CodeHostPublishHost(backend)


class CodeHostPublishHost:
    def __init__(self, backend: CodeHostBackend) -> None:
        #: public so a caller (the CLI) can thread it into ``publish_text``'s
        #: ``code_host`` self-authorship check.
        self.backend = backend

    def write(self, kind: PublishKind, target: str, text: str) -> str:
        pr = pr_ref_from_url(target)
        result = self._write_issue(kind, target, text) if pr is None else self._write_pr(kind, pr, target, text)
        if error := result.get("error"):
            msg = f"the forge refused the {kind.value} write to {target}: {error}"
            raise PublishRefusedError(msg)
        return str(result.get("id", ""))

    def read_back(self, kind: PublishKind, target: str, handle: str) -> str | None:
        pr = pr_ref_from_url(target)
        if kind is PublishKind.COMMENT:
            if pr is None:
                return _comment_body(self.backend.list_issue_comments(issue_url=target), handle)
            return _comment_body(self.backend.list_pr_comments(repo=pr.slug, pr_iid=pr.pr_id), handle)
        if pr is None:
            issue = self.backend.get_issue(target)
            return None if issue.get("error") else description_of(issue)
        if (message := self.read_pr_text(target)) is None:
            return None
        return message.title if kind is PublishKind.PR_TITLE else message.body

    def read_pr_text(self, target: str) -> PrMessage | None:
        """The pull request's title and description in one read, ``None`` when it cannot be read."""
        if (pr := pr_ref_from_url(target)) is None:
            return None
        return self.backend.fetch_pr_message(slug=pr.slug, pr_id=pr.pr_id)

    def _write_issue(self, kind: PublishKind, target: str, text: str) -> RawAPIDict:
        if kind is PublishKind.PR_TITLE:
            msg = f"a {kind.value} needs a pull request or merge request URL; {target} is not one"
            raise PublishRefusedError(msg)
        if kind is PublishKind.COMMENT:
            return self.backend.post_issue_comment(issue_url=target, body=text)
        return write_issue_description(self.backend, issue_url=target, body=text)

    def _write_pr(self, kind: PublishKind, pr: PrRef, target: str, text: str) -> RawAPIDict:
        if kind is PublishKind.COMMENT:
            return self.backend.post_pr_comment(repo=pr.slug, pr_iid=pr.pr_id, body=text)
        writer = self._pr_text_writer(target)
        if not confirms_pr_url(self.backend, pr, target):
            msg = f"the configured forge did not confirm the requested URL {target}"
            raise PublishRefusedError(msg)
        if kind is PublishKind.PR_TITLE:
            return writer.update_pr_title(pr_url=target, title=text)
        return writer.update_pr_body(pr_url=target, body=text)

    def _pr_text_writer(self, target: str) -> PrTextWriter:
        if not isinstance(self.backend, PrTextWriter):
            msg = f"the code host behind {target} cannot rewrite a PR title or body through publish"
            raise PublishRefusedError(msg)
        return self.backend


def _comment_body(comments: list[RawAPIDict], handle: str) -> str | None:
    body = next((c.get("body") for c in comments if str(c.get("id")) == handle), None)
    return body if isinstance(body, str) else None
