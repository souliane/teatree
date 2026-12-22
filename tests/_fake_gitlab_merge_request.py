import datetime as dt
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import ClassVar
from unittest.mock import Mock, patch

from teatree.core.merge.train_scan import record_factory_join
from teatree.forge_client.gitlab_merge_request import GATE_NOTE_MARKER, GitLabMergeRequest
from teatree.seam_default.overlay import DefaultOverlay
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url
from tests._scoped_sleep import sleep_recorded

HEAD = "c0ffee1234567890c0ffee1234567890c0ffee12"
MERGED_SHA = "feedbead1234567890feedbead1234567890feed"
PUSHED_AT = "2026-10-05T09:00:00Z"
COMMITTED_LONG_BEFORE_PUSH = "2026-10-05T07:00:00Z"
BEFORE_PUSH = "2026-10-05T08:00:00Z"
AFTER_PUSH = "2026-10-05T10:00:00Z"


def colleague_note(at: str = BEFORE_PUSH, *, resolved: bool = True) -> RawAPIDict:
    return {
        "notes": [
            {
                "author": {"username": "a-colleague"},
                "created_at": at,
                "system": False,
                "resolvable": True,
                "resolved": resolved,
            }
        ]
    }


def approval(login: str, at: str) -> RawAPIDict:
    return {"user": {"username": login}, "approved_at": at}


@dataclass
class FakeMergeRequest:
    url: str
    state: str = "opened"
    draft: bool = False
    pipeline: str = "success"
    approvers: list[RawAPIDict] = field(default_factory=list)
    approvals_left: int = 0
    threads: list[RawAPIDict] = field(default_factory=lambda: [colleague_note()])
    reviewers: list[str] = field(default_factory=list)
    merge_trains: bool = False
    committed: str = PUSHED_AT
    has_conflicts: bool = False
    merge_status: str = "can_be_merged"
    target_branch: str = "main"
    source_branch: str = ""
    username: str = "factory-bot"
    author: str = "factory-bot"
    bot: bool = False
    merged_by: str = "the-owner"
    token: str = "not-a-real-credential"
    gate_notes: list[RawAPIDict] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)
    merged_at: str = field(default_factory=lambda: dt.datetime.now(dt.UTC).isoformat())
    title: str = ""
    commits_by: list[RawAPIDict] = field(default_factory=list)
    train_status: str = ""
    train_car_id: int = 0
    joining_train: bool = False
    listed_pipelines: list[RawAPIDict] = field(default_factory=list)
    # An open merge request changes at least one file; this one changes no e2e spec.
    diffs: list[RawAPIDict] = field(
        default_factory=lambda: [{"new_path": "README.md", "old_path": "README.md", "deleted_file": False}]
    )
    head: str = HEAD

    @property
    def slug(self) -> str:
        ref = pr_ref_from_url(self.url)
        return ref.slug if ref else ""

    @property
    def iid(self) -> int:
        ref = pr_ref_from_url(self.url)
        return ref.pr_id if ref else 0

    def train_car(self) -> RawAPIDict | None:
        car = {"id": self.train_car_id, "status": self.train_status, "created_at": PUSHED_AT}
        return car if self.train_status else None

    def leave_train(self) -> None:
        self.train_status = ""
        self.writes.append("leave_train")

    def pipelines(self) -> list[RawAPIDict]:
        return self.listed_pipelines

    def detail(self) -> RawAPIDict:
        return {
            "title": self.title,
            "state": self.state,
            "draft": self.draft,
            "merge_commit_sha": MERGED_SHA,
            "merged_at": self.merged_at,
            "sha": self.head,
            "has_conflicts": self.has_conflicts,
            "merge_status": self.merge_status,
            "target_branch": self.target_branch,
            "source_branch": self.source_branch,
            "author": {"username": self.author, "bot": self.bot},
            "merge_user": {"username": self.merged_by},
            "head_pipeline": {"sha": self.head, "status": self.pipeline},
            "reviewers": [{"username": login} for login in self.reviewers],
            "merge_when_pipeline_succeeds": self.joining_train,
        }

    def current_username(self) -> str:
        return self.username

    def gate_note(self, _author: str) -> RawAPIDict | None:
        return self.gate_notes[0] if self.gate_notes else None

    def post_note(self, body: str) -> None:
        if GATE_NOTE_MARKER not in body:
            self.threads.append({"notes": [{"author": {"username": self.username}, "body": body, "system": False}]})
            self.writes.append("operator-note")
            return
        self.gate_notes.append({"id": 700, "body": body, "author": {"username": self.username}})
        self.writes.append("post")

    def edit_gate_note(self, note_id: int, body: str) -> None:
        assert note_id == self.gate_notes[0]["id"]
        self.gate_notes[0]["body"] = body
        self.writes.append("put")

    def approvals(self) -> RawAPIDict:
        return {"approved_by": self.approvers, "approvals_left": self.approvals_left}

    def discussions(self) -> list[RawAPIDict]:
        return self.threads

    def project_settings(self) -> RawAPIDict:
        return {"merge_trains_enabled": self.merge_trains}

    def commits(self) -> list[RawAPIDict]:
        return self.commits_by

    def changes(self) -> list[RawAPIDict]:
        return self.diffs

    def versions(self) -> list[RawAPIDict]:
        return [
            {"head_commit_sha": "0ld" + HEAD[3:], "created_at": "2026-10-04T12:00:00Z"},
            {"head_commit_sha": self.head, "created_at": PUSHED_AT},
        ]

    def head_pushed_at(self, head: str) -> dt.datetime:
        return max(
            dt.datetime.fromisoformat(str(v["created_at"])) for v in self.versions() if v["head_commit_sha"] == head
        )

    # No production caller: answering the retired commit-date read keeps a regression to it observable.
    def committed_at(self, _sha: str) -> dt.datetime:
        return dt.datetime.fromisoformat(self.committed)


@dataclass
class ForgeHostOf:
    """The code host core's review reads go through, answering from one fake merge request as GitLab does."""

    forge: ClassVar[str] = "gitlab"
    merge_request: Callable[[], "FakeMergeRequest"]

    def get_pr_author(self, *, pr_url: str) -> str:
        del pr_url
        return self.merge_request().author

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        del repo, pr_iid
        merge_request = self.merge_request()
        approvals = merge_request.approvers
        raw = [
            note
            for thread in merge_request.discussions()
            if isinstance(notes := thread.get("notes"), list)
            for note in notes
        ]
        return [*raw, *({"author": entry["user"], "state": "APPROVED"} for entry in approvals)]


def approved_by_a_listed_colleague(url: str, head: str, *, owner: str) -> "FakeMergeRequest":
    """*url* at *head*, approved by a colleague the factory lists as an admin, on an instance *owner* holds."""
    from teatree.ops.models import Operator
    from teatree.ops.models.operator import OperatorRole

    Operator.objects.get_or_create(
        gitlab_handle=owner, defaults={"slack_id": "U-THE-OWNER", "role": OperatorRole.ADMIN, "holds_merge_pool": True}
    )
    Operator.objects.get_or_create(
        gitlab_handle="a-colleague", defaults={"slack_id": "U-A-COLLEAGUE", "role": OperatorRole.ADMIN}
    )
    return FakeMergeRequest(url, head=head, approvers=[approval("a-colleague", AFTER_PUSH)])


def reading_the_car_as_the_default_instance() -> AbstractContextManager[object]:
    """The suite's overlay answers no train car; the default instance's hook is the one a join reads it through."""
    return patch("teatree.core.merge.train_scan.registered_overlays", return_value=[DefaultOverlay()])


def factory_joins(ref: PrRef, head: str, text: str, *, car: str) -> None:
    """The factory's own train join of *ref* at *head*; *car* is the request's own car read right after, "" for none."""
    riding = Mock(train_car=Mock(return_value={"id": int(car), "status": "idle"} if car else None))
    with (
        reading_the_car_as_the_default_instance(),
        patch.object(GitLabMergeRequest, "for_url", return_value=riding),
        sleep_recorded(),
    ):
        record_factory_join(
            ref, head, text, url=f"https://gitlab.com/{ref.slug}/-/merge_requests/{ref.pr_id}", riding_before=""
        )
