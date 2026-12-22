"""The repository, branch and head the forge reports for a merge request."""

from dataclasses import dataclass

from teatree.core.intake.forge_payload import head_sha, source_branch_of, web_page_of
from teatree.git_sha import is_full_git_sha
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url


@dataclass(frozen=True, slots=True)
class MergeRequestSource:
    repo: str
    branch: str
    head: str

    @classmethod
    def from_listing(cls, ref: PrRef, raw: RawAPIDict, head: str) -> "MergeRequestSource":
        page = web_page_of(raw)
        listed = pr_ref_from_url(page) if page else ref
        repo = _repository(ref, raw) if listed and listed.same_pr(ref) else ""
        return cls(repo, source_branch_of(raw), head if head == head_sha(raw) else "")

    @property
    def refusal(self) -> str:
        if not self.branch.strip():
            return "its source branch is unreadable"
        if not self.repo:
            return "its source repository is unreadable"
        return "" if is_full_git_sha(self.head) else "its source head is unreadable"

    def record(self) -> dict[str, str]:
        return {"repo": self.repo, "branch": self.branch, "head": self.head}


def same_gitlab_project(raw: RawAPIDict) -> bool | None:
    source, target = raw.get("source_project_id"), raw.get("target_project_id")
    if type(source) is not int or type(target) is not int or min(source, target) < 1:
        return None
    return source == target


def _repository(ref: PrRef, raw: RawAPIDict) -> str:
    if ref.host_kind == "github":
        head = raw.get("head")
        repo = head.get("repo") if isinstance(head, dict) else None
        name = repo.get("full_name") if isinstance(repo, dict) else ""
    else:
        same = same_gitlab_project(raw)
        if same is None:
            return ""
        if same:
            return ref.slug
        source = raw["source_project_id"]
        project = raw.get("source_project")
        name = project.get("path_with_namespace") if isinstance(project, dict) and project.get("id") == source else ""
        if isinstance(name, str) and name.casefold() == ref.slug.casefold():
            return ""
    return name if isinstance(name, str) and "/" in name and all(name.split("/")) else ""


def already_merged(raw: RawAPIDict) -> bool:
    return raw.get("merged") is True or raw.get("state") == "merged" or bool(raw.get("merged_at"))
