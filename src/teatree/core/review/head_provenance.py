"""Where a merge request's head branch comes from: the one rule that holds a merge for a person whoever wrote it.

A head in a fork or another project always needs a person. A head the forge could not report needs one too,
unless the repository is proven private or internal.
"""

from dataclasses import dataclass
from urllib.parse import urlsplit

FOREIGN_HEAD_SKIP_REASON = "fork_requires_human_approval"
UNREAD_HEAD_SKIP_REASON = "head_provenance_unread_public_repo"


def _host_prefixed_slug(slug: str, *, pr_url: str = "") -> str:
    first_segment_has_host = "/" in slug and "." in slug.split("/", 1)[0]
    if not first_segment_has_host and pr_url:
        host = urlsplit(pr_url).hostname
        return f"{host.lower()}/{slug}" if host else slug
    return slug


def _visibility_verdict(slug: str, *, pr_url: str) -> str | None:
    from teatree.hooks import _private_repo_entries, _repo_visibility

    return _private_repo_entries.private_repo_visibility(_host_prefixed_slug(slug, pr_url=pr_url), ops=_repo_visibility)


def repo_is_internal(slug: str, *, pr_url: str) -> bool:
    return _visibility_verdict(slug, pr_url=pr_url) in {"PRIVATE", "INTERNAL"}


@dataclass(frozen=True, slots=True)
class MergeHead:
    slug: str
    pr_url: str
    same_repo: bool | None

    def needs_person(self) -> bool:
        if self.same_repo is True:
            return False
        if self.same_repo is False:
            return True
        return not repo_is_internal(self.slug, pr_url=self.pr_url)

    def skip_reason(self) -> str:
        return FOREIGN_HEAD_SKIP_REASON if self.same_repo is False else UNREAD_HEAD_SKIP_REASON

    def refusal(self) -> str:
        if self.same_repo is False:
            return (
                "its head branch is in a fork or another project, which always needs a person to merge it "
                "after an adversarial review (§17.4.3 provenance gate)."
            )
        return (
            "the forge could not report where its head branch lives and the repository is not proven private "
            "(§17.4.3 provenance gate). Retry once the forge answers, or merge it by hand after an adversarial review."
        )
