"""Pictures in a GitHub comment: files of the pull request's own branch, embedded at the address of its head.

GitHub's API takes no uploads. An address on github.com itself is opened by the reader's browser with the reader's own
sign-in, so a picture of a private repository shows to everyone who can read that repository and to nobody else. The
commit stays on the forge after the branch is merged and deleted, and the address with it.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Self
from urllib.parse import quote, unquote

from teatree.backends.github.api import RepositoryFile, api_get
from teatree.backends.github.pr_content import UnreadableContentError, blobs_at
from teatree.core.backend_protocols import PullRequestHead, UploadVerification
from teatree.types import RawAPIDict
from teatree.utils.forge import FORGE_HOSTS
from teatree.utils.media import MAGIC_PREFIX_LEN, MediaKind, content_matches_kind, media_kind
from teatree.utils.run import CommandFailedError

_ADDRESS = re.compile(
    rf"https://{re.escape(FORGE_HOSTS['github'])}/(?P<repo>[^/\s]+/[^/\s]+)/blob/(?P<sha>[0-9a-f]{{40}})/"
    r"(?P<path>[^?#\s]+)\?raw=true"
)


@dataclass(frozen=True, slots=True)
class PictureAddress:
    repo: str
    sha: str
    path: str

    @classmethod
    def parse(cls, url: object) -> Self | None:
        match = _ADDRESS.fullmatch(url) if isinstance(url, str) else None
        return cls(match["repo"], match["sha"], unquote(match["path"])) if match else None

    @property
    def url(self) -> str:
        return f"https://{FORGE_HOSTS['github']}/{self.repo}/blob/{self.sha}/{quote(self.path)}?raw=true"


def committed_picture(filepath: str, *, head: PullRequestHead | None, token: str) -> RawAPIDict:
    """The address of *filepath* in the pull request's head, found by its content; an ``error`` says what is missing."""
    picture = Path(filepath)
    if media_kind(picture) is not MediaKind.IMAGE:
        return {"error": "GitHub shows pictures from a repository's files and plays no clip from them"}
    if head is None or not head.sha:
        return {"error": "the head of the pull request is not known, and GitHub shows only the pictures it holds"}
    try:
        blobs = blobs_at(head.repo, head.sha, token=token)
    except UnreadableContentError as exc:
        return {"error": str(exc)}
    wanted = _blob_id(picture.read_bytes())
    paths = sorted((path for path, blob in blobs.items() if blob == wanted), key=lambda p: Path(p).name != picture.name)
    if not paths:
        return {
            "error": f"it is no file of {head.repo} at {head.sha[:12]}, and GitHub takes no uploads. Commit it on the "
            "pull request's branch with `e2e write-test-plan --embed-captures`, push, and post again"
        }
    return {"url": PictureAddress(head.repo, head.sha, paths[0]).url}


def _blob_id(content: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(content) + content, usedforsecurity=False).hexdigest()


def read_back(repo: str, picture: RawAPIDict, *, token: str) -> UploadVerification:
    """Whether everyone who reads a comment on *repo* sees *picture*: its bytes are there, and its repository is open.

    A picture of the comment's own repository is as readable as the comment. One of another repository counts only
    when that repository is public.
    """
    if error := picture.get("error"):
        return UploadVerification(ok=False, embed_url="", detail=str(error))
    address = PictureAddress.parse(picture.get("url"))
    if address is None:
        return UploadVerification(ok=False, embed_url="", detail=f"no picture address of GitHub: {picture}")
    try:
        if address.repo.casefold() != repo.casefold() and not _is_public(address.repo, token=token):
            detail = f"{address.repo} is not public, so not every reader of {repo} sees it"
            return UploadVerification(ok=False, embed_url=address.url, detail=detail)
        content = RepositoryFile.read(address.repo, address.path, sha=address.sha, token=token)
    except CommandFailedError as exc:
        return UploadVerification(ok=False, embed_url=address.url, detail=exc.stderr.strip()[:300])
    kind = media_kind(address.path)
    if kind is not MediaKind.IMAGE or not content_matches_kind(content[:MAGIC_PREFIX_LEN], kind):
        detail = f"the file there is no picture ({len(content)} bytes)"
        return UploadVerification(ok=False, embed_url=address.url, detail=detail)
    return UploadVerification(ok=True, embed_url=address.url)


def _is_public(repo: str, *, token: str) -> bool:
    repository = api_get(f"repos/{repo}", token=token)
    return isinstance(repository, dict) and repository.get("private") is False
