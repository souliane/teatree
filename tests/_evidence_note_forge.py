"""A code host that holds evidence notes, for tests that record an E2E run against a posted note."""

from dataclasses import dataclass, field
from unittest.mock import patch

from teatree.core.backend_protocols import UploadVerification
from teatree.core.management.commands._test_plan.state import render_head_stamp
from teatree.types import RawAPIDict

BOT = "factory-bot"
_NOTE_CHECK = "teatree.core.management.commands._test_plan.evidence_note_check"


@dataclass(frozen=True, slots=True)
class EvidenceNote:
    """Our posted test plan for *head_sha*, as the forge returns it."""

    note_id: int
    head_sha: str
    author: str = BOT
    marker: str = "acme/frontend!7"
    stated: str = ""
    pictures: tuple[str, ...] = ()

    def raw(self) -> RawAPIDict:
        plan = f"\n\n<!-- t3-e2e-evidence ticket={self.marker} -->" if self.marker else ""
        facts = f"{self.stated}\n\n" if self.stated else ""
        embeds = "".join(f"\n\n![{url.rsplit('/', 1)[-1]}]({url})" for url in self.pictures)
        body = f"## Test Plan\n\n{facts}proof{embeds}\n\n{render_head_stamp(head_sha=self.head_sha)}{plan}"
        return {"id": self.note_id, "author": {"username": self.author}, "body": body}


@dataclass
class NoteForge:
    pr_notes: list[RawAPIDict] = field(default_factory=list)
    issue_notes: list[RawAPIDict] = field(default_factory=list)
    user: str = BOT
    error: Exception | None = None
    read: list[str] = field(default_factory=list)
    uploads: set[str] = field(default_factory=set)
    upload_error: Exception | None = None
    verified: list[tuple[str, str]] = field(default_factory=list)

    def current_user(self) -> str:
        return self.user

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        self.read.append(f"{repo}!{pr_iid}")
        if self.error is not None:
            raise self.error
        return self.pr_notes

    def list_issue_comments(self, *, issue_url: str) -> list[RawAPIDict]:
        self.read.append(issue_url)
        if self.error is not None:
            raise self.error
        return self.issue_notes

    def verify_upload(self, *, repo: str, upload: RawAPIDict) -> UploadVerification:
        url = str(upload.get("url", ""))
        self.verified.append((repo, url))
        if self.upload_error is not None:
            raise self.upload_error
        if url in self.uploads:
            return UploadVerification(ok=True, embed_url=url)
        return UploadVerification(ok=False, embed_url=url, detail="upload fetch returned HTTP 404")


def note_forge(forge: NoteForge | None):
    """Replace the code host ``lifecycle record-e2e-run`` reads the posted note from."""
    return patch(f"{_NOTE_CHECK}.code_host_from_overlay", return_value=forge)
