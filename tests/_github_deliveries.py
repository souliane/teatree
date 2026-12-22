"""Invented GitHub webhook deliveries, shaped after GitHub's documented payloads; every id and name is made up.

A delivery is signed in the test from an invented secret: no signature is committed.
"""

import hashlib
import hmac
import json

from teatree.types import RawAPIDict

APP_ID = 900001
INSTALLATION_ID = 900002
REPO_ID = 900003
OTHER_REPO_ID = 900004
ORG_ID = 900005
REPO = "example-owner/example-repo"
HEAD = "c0ffee" + "0" * 34
SECRET = "an-invented-webhook-secret"
WHEN = "2026-12-01T10:00:00Z"
_SENDER = {"login": "example-person", "type": "User"}
_REPOSITORY = {"id": REPO_ID, "full_name": REPO, "html_url": f"https://github.com/{REPO}", "pushed_at": 1_796_000_000}
_INSTALLATION = {"id": INSTALLATION_ID, "account": {"login": "example-owner"}}


def _pull_request(number: int = 7) -> RawAPIDict:
    return {
        "number": number,
        "title": "Add the example feature",
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "updated_at": WHEN,
        "user": _SENDER,
        "head": {"sha": HEAD, "ref": "example-branch"},
        "base": {"ref": "main"},
    }


def pull_request(action: str = "opened", number: int = 7) -> RawAPIDict:
    return {"action": action, "pull_request": _pull_request(number), "repository": _REPOSITORY, "sender": _SENDER}


def review(state: str = "approved", action: str = "submitted") -> RawAPIDict:
    submitted = {"id": 900010, "state": state, "submitted_at": WHEN, "user": {"login": "example-reviewer"}}
    return {**pull_request(action), "review": submitted}


def issue(action: str = "opened", body: str = "The example issue's text.", previous: str | None = None) -> RawAPIDict:
    found: RawAPIDict = {
        "number": 11,
        "title": "An example issue",
        "body": body,
        "html_url": f"https://github.com/{REPO}/issues/11",
        "updated_at": WHEN,
        "user": _SENDER,
    }
    changes = {"changes": {"body": {"from": previous}}} if previous is not None else {}
    return {"action": action, "issue": found, "repository": _REPOSITORY, "sender": _SENDER, **changes}


def comment(*, when: str = WHEN) -> RawAPIDict:
    issue_part = {"number": 11, "title": "An example issue", "html_url": f"https://github.com/{REPO}/issues/11"}
    said = {"id": 900030, "body": "Please look at the example.", "updated_at": when, "user": _SENDER}
    return {"action": "created", "issue": issue_part, "comment": said, "repository": _REPOSITORY, "sender": _SENDER}


def check_suite(conclusion: str = "success", *, pull_numbers: tuple[int, ...] = (7,)) -> RawAPIDict:
    suite = {
        "id": 900020,
        "head_sha": HEAD,
        "head_branch": "example-branch",
        "status": "completed",
        "conclusion": conclusion,
        "updated_at": WHEN,
        "pull_requests": [{"number": number, "head": {"sha": HEAD}} for number in pull_numbers],
    }
    return {"action": "completed", "check_suite": suite, "repository": _REPOSITORY, "sender": _SENDER}


def push(*, deleted: bool = False) -> RawAPIDict:
    commit = None if deleted else {"id": HEAD, "message": "Change the example", "timestamp": WHEN}
    return {
        "ref": "refs/heads/main",
        "after": HEAD,
        "head_commit": commit,
        "repository": _REPOSITORY,
        "pusher": {"name": "example-person"},
    }


def installation(action: str = "created") -> RawAPIDict:
    return {"action": action, "installation": _INSTALLATION, "repositories": [{"id": REPO_ID}], "sender": _SENDER}


def installation_repositories(action: str = "added") -> RawAPIDict:
    listed = [{"id": OTHER_REPO_ID, "full_name": "example-owner/another-repo"}]
    key = "repositories_added" if action == "added" else "repositories_removed"
    return {"action": action, "installation": _INSTALLATION, key: listed, "sender": _SENDER}


def body_of(payload: RawAPIDict) -> bytes:
    return json.dumps(payload).encode()


def signature(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
