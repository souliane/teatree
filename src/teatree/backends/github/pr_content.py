"""The GitHub reads behind a merge-void content probe: one GraphQL query, compares, and recursive trees.

Every failure is UNREADABLE, never absent: a GraphQL ``errors`` payload, an HTTP 403 or
429, a truncated tree and a default branch that moves mid-probe all refuse the void.
"""

from dataclasses import dataclass
from typing import cast

from teatree.backends.github.api import api_get, api_graphql
from teatree.core.evidence.forge_content import PrContentSnapshot
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError

_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
    repository(owner: $owner, name: $name) {
        defaultBranchRef { name target { oid } }
        pullRequest(number: $number) {
            merged mergeCommit { oid } headRefOid baseRefOid
            timelineItems(last: 100, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT, BASE_REF_FORCE_PUSHED_EVENT]) {
                nodes {
                    __typename
                    ... on HeadRefForcePushedEvent { createdAt beforeCommit { oid } afterCommit { oid } }
                    ... on BaseRefForcePushedEvent { createdAt beforeCommit { oid } afterCommit { oid } }
                }
            }
        }
    }
}
"""
_NO_COMMON_ANCESTOR = "No common ancestor"
_ANCESTOR_STATUSES = frozenset({"behind", "identical"})
_DIVERGED_STATUSES = frozenset({"ahead", "diverged"})


class UnreadableContentError(Exception):
    """A read the content of a commit rests on failed or came back incomplete."""


def _at(payload: object, *keys: str) -> object:
    for key in keys:
        payload = payload.get(key) if isinstance(payload, dict) else None
    return payload


def _text(payload: object, *keys: str) -> str:
    value = _at(payload, *keys)
    return value if isinstance(value, str) else ""


def _read(endpoint: str, *, token: str, what: str) -> RawAPIDict:
    try:
        payload = api_get(endpoint, token=token)
    except CommandFailedError as exc:
        msg = f"{what} failed: {exc.stderr.strip()[:300]}"
        raise UnreadableContentError(msg) from exc
    if not isinstance(payload, dict):
        msg = f"{what} returned no JSON object"
        raise UnreadableContentError(msg)
    return cast("RawAPIDict", payload)


def blobs_at(slug: str, sha: str, *, token: str) -> dict[str, str]:
    """Every file of the repository at *sha*, each path with the id of its content."""
    payload = _read(f"repos/{slug}/git/trees/{sha}?recursive=1", token=token, what=f"the tree of {sha[:8]}")
    entries = payload.get("tree")
    if payload.get("truncated") is not False or not isinstance(entries, list):
        msg = f"the tree of {sha[:8]} is truncated or missing"
        raise UnreadableContentError(msg)
    return {
        _text(entry, "path"): _text(entry, "sha")
        for entry in entries
        if _text(entry, "type") in {"blob", "commit"} and _text(entry, "path") and _text(entry, "sha")
    }


@dataclass(frozen=True, slots=True)
class _ForcePush:
    kind: str
    created_at: str
    before: str
    after: str


@dataclass(frozen=True, slots=True)
class _Pull:
    merged: bool
    merge_commit: str
    head: str
    base: str
    default_branch: str
    default_tip: str
    force_pushes: tuple[_ForcePush, ...]

    def earlier(self, kind: str, after: str) -> str:
        """The commit a force-push of *kind* replaced with *after* — the newest such push."""
        pushes = [push for push in self.force_pushes if push.kind == kind and push.after == after and push.before]
        return max(pushes, key=lambda push: push.created_at).before if pushes else ""


class GitHubPrContentReader:
    def __init__(self, token: str) -> None:
        self._token = token

    def snapshot(self, *, slug: str, pr_id: int) -> PrContentSnapshot:
        try:
            return self._snapshot(slug, pr_id)
        except UnreadableContentError as exc:
            return PrContentSnapshot(unreadable=str(exc))

    def _snapshot(self, slug: str, pr_id: int) -> PrContentSnapshot:
        pull = self._pull(slug, pr_id)
        if not pull.merged:
            return PrContentSnapshot(merged=False, default_branch=pull.default_branch, default_tip=pull.default_tip)
        if not pull.merge_commit:
            msg = "the forge reports the PR merged but names no merge commit"
            raise UnreadableContentError(msg)
        rewritten = pull.head == pull.base
        content_head = pull.earlier("HeadRefForcePushedEvent", pull.head) if rewritten else pull.head
        if not content_head:
            msg = "the PR head carries no diff and no earlier head is recorded in its force-push history"
            raise UnreadableContentError(msg)
        merge_base = self._merge_base(slug, pull, content_head)
        snapshot = PrContentSnapshot(
            merged=True,
            merge_commit=pull.merge_commit,
            content_head=content_head,
            merge_base=merge_base,
            default_branch=pull.default_branch,
            default_tip=pull.default_tip,
            content_head_on_default=self._in_history(slug, pull.default_tip, content_head),
            merge_commit_on_default=not rewritten and self._in_history(slug, pull.default_tip, pull.merge_commit),
            base_blobs=blobs_at(slug, merge_base, token=self._token),
            head_blobs=blobs_at(slug, content_head, token=self._token),
            merge_blobs=blobs_at(slug, pull.merge_commit, token=self._token),
            tip_blobs=blobs_at(slug, pull.default_tip, token=self._token),
        )
        if self._branch_tip(slug, pull.default_branch) != pull.default_tip:
            msg = f"the default branch {pull.default_branch} moved during the content probe"
            raise UnreadableContentError(msg)
        return snapshot

    def _read(self, endpoint: str, *, what: str) -> RawAPIDict:
        return _read(endpoint, token=self._token, what=what)

    def _pull(self, slug: str, pr_id: int) -> _Pull:
        owner, _, name = slug.partition("/")
        variables: RawAPIDict = {"owner": owner, "name": name, "number": pr_id}
        try:
            payload = api_graphql(_QUERY, variables, token=self._token)
        except CommandFailedError as exc:
            msg = f"the pull request query failed: {exc.stderr.strip()[:300]}"
            raise UnreadableContentError(msg) from exc
        if errors := payload.get("errors"):
            messages = [_text(error, "message") for error in errors] if isinstance(errors, list) else [str(errors)]
            msg = f"the pull request query returned GraphQL errors: {'; '.join(messages)}"
            raise UnreadableContentError(msg)
        repo, pull = _at(payload, "data", "repository"), _at(payload, "data", "repository", "pullRequest")
        if not isinstance(pull, dict) or not _text(repo, "defaultBranchRef", "target", "oid"):
            msg = "the pull request query named no pull request or default branch"
            raise UnreadableContentError(msg)
        nodes = _at(pull, "timelineItems", "nodes")
        return _Pull(
            merged=pull.get("merged") is True,
            merge_commit=_text(pull, "mergeCommit", "oid"),
            head=_text(pull, "headRefOid"),
            base=_text(pull, "baseRefOid"),
            default_branch=_text(repo, "defaultBranchRef", "name"),
            default_tip=_text(repo, "defaultBranchRef", "target", "oid"),
            force_pushes=tuple(
                _ForcePush(
                    _text(node, "__typename"),
                    _text(node, "createdAt"),
                    _text(node, "beforeCommit", "oid"),
                    _text(node, "afterCommit", "oid"),
                )
                for node in (nodes if isinstance(nodes, list) else [])
            ),
        )

    def _compare(self, slug: str, base: str, head: str) -> RawAPIDict | None:
        """``None`` when the two commits share no ancestor — a definite answer, unlike any other failure."""
        try:
            compared = api_get(f"repos/{slug}/compare/{base}...{head}", token=self._token)
        except CommandFailedError as exc:
            if _NO_COMMON_ANCESTOR in exc.stderr:
                return None
            msg = f"compare {base[:8]}...{head[:8]} failed: {exc.stderr.strip()[:300]}"
            raise UnreadableContentError(msg) from exc
        if not isinstance(compared, dict):
            msg = f"compare {base[:8]}...{head[:8]} returned no JSON object"
            raise UnreadableContentError(msg)
        return cast("RawAPIDict", compared)

    def _merge_base(self, slug: str, pull: _Pull, content_head: str) -> str:
        compared = self._compare(slug, pull.base, content_head)
        if compared is None and (earlier_base := pull.earlier("BaseRefForcePushedEvent", pull.base)):
            compared = self._compare(slug, earlier_base, content_head)
        merge_base = _text(compared, "merge_base_commit", "sha")
        if not merge_base:
            msg = f"no merge base between the PR base and the content head {content_head[:8]}"
            raise UnreadableContentError(msg)
        return merge_base

    def _in_history(self, slug: str, tip: str, sha: str) -> bool:
        compared = self._compare(slug, tip, sha)
        status = _text(compared, "status")
        if compared is None or status in _DIVERGED_STATUSES:
            return False
        if status in _ANCESTOR_STATUSES:
            return True
        msg = f"compare {tip[:8]}...{sha[:8]} returned an unknown status {status!r}"
        raise UnreadableContentError(msg)

    def _branch_tip(self, slug: str, branch: str) -> str:
        return _text(self._read(f"repos/{slug}/git/ref/heads/{branch}", what=f"the {branch} ref"), "object", "sha")
