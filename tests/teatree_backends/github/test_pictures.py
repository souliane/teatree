"""A GitHub comment shows files of the pull request's own branch, and each is read back as the comment's readers see it."""

import subprocess
from pathlib import Path

import httpx
import pytest

from teatree.backends.github import GitHubCodeHost
from teatree.core.backend_protocols import PullRequestHead
from teatree.types import RawAPIDict
from tests._github_api_fake import TOKEN, FakeGitHub

SHOP = "acme/shop"
SERVICE = "acme/prices"
HEAD = "a" * 40
PNG = b"\x89PNG\r\n\x1a\n" + b"desk lamp"
PATH = "test-plans/evidence/shop-7/local/desk lamp (1).png"
QUOTED = "test-plans/evidence/shop-7/local/desk%20lamp%20%281%29.png"
ADDRESS = f"https://github.com/{SHOP}/blob/{HEAD}/{QUOTED}?raw=true"


def _host() -> GitHubCodeHost:
    return GitHubCodeHost(token=TOKEN)


def _blob(path: Path) -> str:
    return subprocess.run(["git", "hash-object", path], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def capture(tmp_path: Path) -> Path:
    picture = tmp_path / "desk lamp (1).png"
    picture.write_bytes(PNG)
    return picture


def _tree(fake: FakeGitHub, files: dict[str, str], *, truncated: bool = False) -> None:
    entries = [{"type": "blob", "path": path, "sha": sha} for path, sha in files.items()]
    fake.answer("GET", f"/repos/{SHOP}/git/trees/{HEAD}?recursive=1", {"truncated": truncated, "tree": entries})


def _serve_file(fake: FakeGitHub, content: bytes, *, repo: str = SHOP) -> None:
    fake.rest[f"GET /repos/{repo}/contents/{QUOTED}?ref={HEAD}"] = httpx.Response(200, content=content)


def _committed(filepath: Path, fake: FakeGitHub, *, sha: str = HEAD) -> RawAPIDict:
    with fake.serving():
        return _host().upload_file(repo=SHOP, filepath=str(filepath), head=PullRequestHead(SHOP, sha))


def test_a_capture_the_branch_holds_is_shown_at_the_address_of_the_head(capture: Path) -> None:
    fake = FakeGitHub()
    _tree(fake, {"README.md": "0" * 40, "copy/other.png": _blob(capture), PATH: _blob(capture)})

    assert _committed(capture, fake) == {"url": ADDRESS}


def test_a_capture_the_branch_does_not_hold_names_what_to_do(capture: Path) -> None:
    fake = FakeGitHub()
    _tree(fake, {PATH: "0" * 40})

    error = str(_committed(capture, fake)["error"])

    assert f"no file of {SHOP} at {HEAD[:12]}" in error
    assert "--embed-captures" in error


def test_a_head_that_cannot_be_read_shows_no_picture(capture: Path) -> None:
    fake = FakeGitHub()
    _tree(fake, {PATH: _blob(capture)}, truncated=True)

    assert "truncated" in str(_committed(capture, fake)["error"])
    assert "not known" in str(_committed(capture, fake, sha="")["error"])


def test_a_clip_is_never_shown_from_the_branch(tmp_path: Path) -> None:
    clip = tmp_path / "run.webm"
    clip.write_bytes(b"\x1a\x45\xdf\xa3")

    assert "no clip" in str(_committed(clip, FakeGitHub())["error"])


def test_a_picture_is_read_back_from_the_commit_it_names() -> None:
    fake = FakeGitHub()
    _serve_file(fake, PNG)

    with fake.serving():
        read = _host().verify_upload(repo=SHOP, upload={"url": ADDRESS})

    assert (read.ok, read.embed_url) == (True, ADDRESS)
    assert fake.requests[-1].headers["Accept"] == "application/vnd.github.raw+json"


@pytest.mark.parametrize(
    ("upload", "said"),
    [
        ({"error": "it is no file of acme/shop"}, "it is no file of acme/shop"),
        ({"url": f"https://github.com/{SHOP}/blob/main/shot.png?raw=true"}, "no picture address"),
        ({"url": ADDRESS}, "HTTP 404"),
    ],
)
def test_a_picture_no_reader_would_see_is_refused_with_the_reason(upload: RawAPIDict, said: str) -> None:
    with FakeGitHub().serving():
        read = _host().verify_upload(repo=SHOP, upload=upload)

    assert not read.ok
    assert said in read.detail


def test_a_file_that_is_no_picture_is_refused() -> None:
    fake = FakeGitHub()
    _serve_file(fake, b"version https://git-lfs.github.com/spec/v1")

    with fake.serving():
        read = _host().verify_upload(repo=SHOP, upload={"url": ADDRESS})

    assert not read.ok
    assert "no picture" in read.detail


@pytest.mark.parametrize(("private", "shown"), [(False, True), (True, False)])
def test_a_picture_of_another_repository_counts_only_when_that_one_is_public(*, private: bool, shown: bool) -> None:
    fake = FakeGitHub()
    fake.answer("GET", f"/repos/{SHOP}", {"full_name": SHOP, "private": private})
    _serve_file(fake, PNG)

    with fake.serving():
        read = _host().verify_upload(repo=SERVICE, upload={"url": ADDRESS})

    assert read.ok is shown
    assert ("not public" in read.detail) is private
