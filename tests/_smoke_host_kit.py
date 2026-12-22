"""A code host that answers the smoke issue search and records what it files."""

from teatree.smoke.smoke_ticket import MARKER, SMOKE_LABEL

ISSUE_URL = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/901"


class FakeHost:
    forge = "gitlab"

    def __init__(self, *, open_issues: list[dict[str, object]] | None = None) -> None:
        self.open_issues = open_issues or []
        self.searched: list[tuple[str, str]] = []
        self.created: list[dict[str, object]] = []

    def search_open_issues(self, *, repo: str, query: str) -> list[dict[str, object]]:
        self.searched.append((repo, query))
        return self.open_issues

    def create_issue(self, *, repo: str, title: str, body: str, labels: list[str] | None = None) -> dict[str, object]:
        self.created.append({"repo": repo, "title": title, "body": body, "labels": labels})
        return {"web_url": ISSUE_URL}


def open_smoke_issue() -> dict[str, object]:
    return {"web_url": ISSUE_URL, "labels": [SMOKE_LABEL], "description": f"{MARKER} smoke-box-a-20261116"}
