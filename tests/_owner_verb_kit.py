"""GitLab reads and writes observed at the writer's owner lane."""

import json
import os
import re
import tempfile
import time
from collections.abc import Generator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from itertools import starmap
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from teatree.agent_sandbox.trust import PRIVATE_KEY_SETTING
from teatree.core.models import MergeClear, ReviewVerdict, Ticket
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.owner_request import (
    MERGE_SAFE,
    ClearReceipt,
    ColleagueFacts,
    MergeOptions,
    OwnerRequest,
    Receipts,
    ReviewReceipt,
    Verb,
)
from teatree.forge_writer.receipt_seal import PUBLIC_KEY_SETTING, Claim, seal
from teatree.forge_writer.secret_fetch import SecretUnreadableError
from teatree.forge_writer.user_fallback import UserFallbackStore, inside_factory_repositories
from teatree.utils.gitlab_project_path import canonical_project_path
from tests._fake_gitlab_merge_request import HEAD, FakeMergeRequest
from tests._forge_writer_kit import CrashingTokens, Seen, writer_on_socket

FACTORY = "example-group/tooling/example-factory"
BILLINGAPI = "example-group/tooling/billingapi"
PRODUCT = "example-group/example-product"
PRODUCTS = (PRODUCT, "example-group/example-client", "example-group/example-translations")
COLLEAGUE = "a-colleague"
OWNER = "the-owner"
BOT = "factory-bot"
POOL_TOKEN = "pool-canary-token-4f1c"
GRANT = "example-group/tooling/example-factory#706"
PUSHED_AT = "2026-11-07T08:00:00Z"
APPROVED_AT = "2026-11-07T08:30:00Z"
REVIEW = ReviewReceipt(id=11, verdict=MERGE_SAFE, head=HEAD, reviewer="cold-reviewer-independent")
CLEAR = ClearReceipt(id=41, head=HEAD, live=True)
BOT_SIDE = ColleagueFacts((BOT,), None)
ADMIN_DECIDED = "slack:U-ADMIN"
_MR = re.compile(r"/projects/(?P<project>[^/]+)/merge_requests/(?P<iid>\d+)(?P<tail>/[a-z_]+)?(?:\?|$)")


def cold_review(
    pr_id: int, *, project: str = FACTORY, blast_class: str = "logic", ticket: Ticket | None = None
) -> ReviewVerdict:
    review, _ = ReviewVerdict.objects.update_or_create(
        pr_id=pr_id,
        slug=project,
        reviewed_sha=HEAD,
        verdict=ReviewVerdict.Verdict.MERGE_SAFE,
        reviewer_identity=REVIEW.reviewer,
        defaults={"blast_class": blast_class, "gh_verify_result": MergeClear.VerifyResult.GREEN, "ticket": ticket},
    )
    return review


def issued_clear(pr_id: int, *, project: str = FACTORY) -> MergeClear:
    return MergeClear.objects.create(
        pr_id=pr_id,
        slug=project,
        reviewed_sha=HEAD,
        reviewer_identity=REVIEW.reviewer,
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.LOGIC,
    )


# One worker key for the whole run: the writer under test checks with its public half, the worker signs with it.
WORKER_KEY = Ed25519PrivateKey.generate()
_RAW = {"encoding": serialization.Encoding.Raw}


_REAL_MERGE_REQUEST_READ = GitLabMergeRequest.__dict__["for_url"]


@contextmanager
def receipt_keys() -> Generator[tuple[Path, Path]]:
    """The worker's key, the writer's public one, and a readable merge request unless the test serves its own."""
    with tempfile.TemporaryDirectory(prefix="receipt-keys") as directory, ExitStack() as stack:
        private, public = Path(directory, "trust.key"), Path(directory, "worker.pub")
        private.write_bytes(
            WORKER_KEY.private_bytes(
                **_RAW, format=serialization.PrivateFormat.Raw, encryption_algorithm=serialization.NoEncryption()
            )
        )
        public.write_bytes(WORKER_KEY.public_key().public_bytes(**_RAW, format=serialization.PublicFormat.Raw))
        stack.enter_context(
            patch.dict(os.environ, {PRIVATE_KEY_SETTING: str(private), PUBLIC_KEY_SETTING: str(public)})
        )
        if GitLabMergeRequest.__dict__["for_url"] is _REAL_MERGE_REQUEST_READ:
            stack.enter_context(readable_merge_requests())
        yield private, public


@contextmanager
def readable_merge_requests() -> Generator[None]:
    """The worker's own read of any merge request: an opened one that is not Renovate's."""
    with patch.object(GitLabMergeRequest, "for_url", FakeMergeRequest):
        yield


def signed(
    asked: OwnerRequest, receipts: Receipts, signer: Ed25519PrivateKey = WORKER_KEY, **claimed: object
) -> OwnerRequest:
    path = canonical_project_path(asked.project) or asked.project
    claim = Claim(path, asked.iid, asked.head, int(time.time()) + 300, asked.verb.value, asked.sealed_text)
    return replace(asked, receipt=seal(receipts, replace(claim, **claimed), signer))


def pool_secret(**changes: object) -> str:
    return json.dumps(
        {"handle": OWNER, "token": POOL_TOKEN, "projects": [FACTORY, BILLINGAPI], "until": "2098-01-01", "ref": GRANT}
        | changes
    )


def pool(secret: str | None = None) -> UserFallbackStore:
    text = pool_secret() if secret is None else secret
    return UserFallbackStore(fetch=lambda: text, admits=inside_factory_repositories, noun="owner pool")


def owner_pool(secret: str | None = None) -> UserFallbackStore:
    """The pool as the writer builds it: the factory repositories and the product repositories."""
    text = pool_secret(projects=[FACTORY, BILLINGAPI, *PRODUCTS]) if secret is None else secret
    return UserFallbackStore(fetch=lambda: text, admits=None, noun="owner pool")


def request(verb: Verb = Verb.APPROVE, *, receipts: Receipts | None = None, **changes: object) -> OwnerRequest:
    """A request as the worker sends it, its receipt signed over the request's own merge request and head."""
    fields: dict[str, object] = {
        "verb": verb,
        "project": FACTORY,
        "iid": 593,
        "head": HEAD,
        "account": OWNER,
        "run": "test-run",
        "note": "Reviewed: every gate passed.",
        "merge": MergeOptions(merge_commit_message="feat: a change", squash_commit_message="feat: a change"),
    }
    return signed(
        OwnerRequest(**(fields | changes)),
        Receipts(REVIEW, CLEAR, BOT_SIDE, ADMIN_DECIDED) if receipts is None else receipts,
    )


@dataclass
class CountingForge:
    head: str = HEAD
    author: str = BOT
    author_is_bot: bool = False
    source_branch: str = "factory/593-x"
    state: str = "opened"
    draft: bool = False
    pipeline_status: str = "success"
    pipeline_sha: str = HEAD
    discussions: list[dict[str, object]] = field(default_factory=list)
    draft_notes: object = field(default_factory=list)
    approvers: list[tuple[str, str]] = field(default_factory=list)
    approvals_left: int = 0
    earlier_heads: tuple[str, ...] = ()
    swallow_approval: bool = False
    squash_on_merge: bool = False
    squashes_anyway: bool = False
    merge_method: str = "merge"
    merge_trains: bool = False
    title: str = "feat: a change"
    description: str = ""
    merge_commit_sha: str = ""
    squash_commit_sha: str = ""
    merger: str = ""
    unreadable: tuple[str, ...] = ()
    unreadable_after_first: tuple[str, ...] = ()
    reads: list[tuple[str, str]] = field(default_factory=list)
    writes: list[tuple[str, str, str, object]] = field(default_factory=list)

    def get(self, url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        token = headers.get("PRIVATE-TOKEN", "")
        self.reads.append((url, token))
        http = httpx.Request("GET", url)
        if self._fails(url):
            return httpx.Response(500, json={}, request=http)
        return httpx.Response(200, json=self._read(url), request=http)

    def request(
        self, method: str, url: str, *, headers: dict[str, str], json: object = None, **_: object
    ) -> httpx.Response:
        self.writes.append((method, unquote(url), headers.get("PRIVATE-TOKEN", ""), json))
        match = _MR.search(url)
        tail = (match["tail"] or "") if match else ""
        http = httpx.Request(method, url)
        if tail == "/notes":
            self.discussions.append({"notes": [{"id": 900, "author": {"username": OWNER}, "body": str(json)}]})
            return httpx.Response(201, json={"id": 900}, request=http)
        if tail == "/approve":
            if not self.swallow_approval:
                self.approvers.append((OWNER, APPROVED_AT))
            return httpx.Response(201, json={"approved": True}, request=http)
        if "/merge_trains/" in url:
            car = {"id": 77, "merge_request": {"iid": int(url.rpartition("/")[2])}, "status": "idle"}
            return httpx.Response(201, json=[car], request=http)
        self.state = "merged"
        landed = {"state": "merged", "merge_commit_sha": "feedbeef" * 5}
        landed |= {"squash_commit_sha": "5ca5ca5c" * 5} if self.squashes_anyway else {}
        return httpx.Response(200, json=landed, request=http)

    def _fails(self, url: str) -> bool:
        path = url.partition("?")[0]
        earlier = sum(1 for read, _token in self.reads[:-1] if read.partition("?")[0] == path)
        return any(path.endswith(suffix) for suffix in self.unreadable) or bool(
            earlier and any(path.endswith(suffix) for suffix in self.unreadable_after_first)
        )

    @property
    def landed(self) -> list[tuple[str, str]]:
        return [(method, url.rpartition("/")[2]) for method, url, _token, _body in self.writes]

    def _read(self, url: str) -> object:
        path = url.partition("?")[0]
        if path.endswith("/personal_access_tokens/self"):
            return {"scopes": ["api"], "user_id": 71, "expires_at": "2099-01-01"}
        if path.endswith("/user"):
            return {"id": 71, "username": OWNER}
        match = _MR.search(url)
        if match is None:
            return {"id": 4001, "merge_method": self.merge_method, "merge_trains_enabled": self.merge_trains}
        tail = match["tail"] or ""
        return {
            "": self._detail,
            "/pipelines": self._pipelines,
            "/discussions": lambda: self.discussions,
            "/draft_notes": lambda: self.draft_notes,
            "/approvals": lambda: {
                "approved_by": list(starmap(self._approval, self.approvers)),
                "approvals_left": self.approvals_left,
            },
            "/versions": lambda: [
                *({"head_commit_sha": head, "created_at": "2026-11-07T07:00:00Z"} for head in self.earlier_heads),
                {"head_commit_sha": self.head, "created_at": PUSHED_AT},
            ],
        }[tail]()

    def _detail(self) -> dict[str, object]:
        return {
            "state": self.state,
            "draft": self.draft,
            "sha": self.head,
            "author": {"username": self.author, "bot": self.author_is_bot},
            "source_branch": self.source_branch,
            "squash": self.squash_on_merge,
            "merge_commit_sha": self.merge_commit_sha or None,
            "squash_commit_sha": self.squash_commit_sha or None,
            "merge_user": {"username": self.merger} if self.merger else None,
            "title": self.title,
            "description": self.description,
        }

    def _pipelines(self) -> list[dict[str, object]]:
        return [{"id": 1, "sha": self.pipeline_sha, "status": self.pipeline_status, "ref": "factory/593-x"}]

    @staticmethod
    def _approval(login: str, at: str) -> dict[str, object]:
        return {"user": {"username": login}, "approved_at": at}


def thread(*, resolved: bool) -> dict[str, object]:
    return {"notes": [{"author": {"username": "a-colleague"}, "resolvable": True, "resolved": resolved, "body": "x"}]}


class ForgePerMergeRequest:
    """One counting forge per merge request, so merge requests in one pass share neither approvals nor notes."""

    def __init__(self, *iids: int) -> None:
        self.by_iid = {iid: CountingForge() for iid in iids}
        self.shared = CountingForge()
        self.landed: list[tuple[int, str, str]] = []

    def get(self, url: str, *, headers: dict[str, str], **extra: object) -> httpx.Response:
        return self._of(url).get(url, headers=headers, **extra)

    def request(
        self, method: str, url: str, *, headers: dict[str, str], json: object = None, **extra: object
    ) -> httpx.Response:
        response = self._of(url).request(method, url, headers=headers, json=json, **extra)
        if (match := _MR.search(url)) and match["tail"]:
            self.landed.append((int(match["iid"]), method, match["tail"].lstrip("/")))
        return response

    def _of(self, url: str) -> CountingForge:
        match = _MR.search(url)
        return self.by_iid[int(match["iid"])] if match else self.shared


@contextmanager
def writer_with_owner_pool(
    forge: CountingForge | ForgePerMergeRequest,
    owner_pool: UserFallbackStore | None = None,
    *,
    limits: WriteLimits | None = None,
) -> Generator[tuple[str, Seen]]:
    with (
        receipt_keys(),
        writer_on_socket(tokens=CrashingTokens(), limits=limits) as (socket_path, seen, _answers),
        patch("teatree.forge_writer.views.owner_pool", return_value=owner_pool or pool()),
        patch("teatree.forge_client.pool.api.get", forge.get),
        patch("teatree.forge_writer.transport.pooled_http.request", forge.request),
    ):
        yield socket_path, seen


def no_own_token_of_the_person() -> AbstractContextManager[object]:
    return patch("teatree.forge_writer.user_fallback.fetch_secret", side_effect=SecretUnreadableError)


def post_verb(socket_path: str, verb: Verb, body: object) -> httpx.Response:
    with httpx.Client(transport=httpx.HTTPTransport(uds=socket_path), base_url="http://forge-writer") as client:
        return client.post(f"/v1/{verb.value}", content=json.dumps(body), headers={"content-type": "application/json"})
