import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote

import httpx

BILLINGAPI = "example-group/tooling/billingapi"
FACTORY = "example-group/tooling/example-factory"
BOT = "factory-bot"
TOKENS = {"gitlab_token": "owner-token", "gitlab_factory_bot_token": "bot-token"}
_ITEM = re.compile(r"^/api/v4/projects/(?P<project>[^/]+)/(?P<kind>issues|merge_requests)(?:/(?P<iid>\d+))?$")
_LABELS = re.compile(r"^/api/v4/projects/(?P<project>[^/]+)/labels$")
_PROJECT = re.compile(r"^/api/v4/projects/(?P<project>[^/]+)$")


def project_named(request: httpx.Request) -> httpx.Response | None:
    """The answer to the read that confirms a write's project path: the path the request names."""
    match = _PROJECT.match(request.url.raw_path.decode().partition("?")[0])
    if match is None or request.method != "GET":
        return None
    return httpx.Response(200, json={"path_with_namespace": unquote(match["project"])})


@dataclass
class FakeGitLab:
    items: dict[tuple[str, str, int], dict] = field(default_factory=dict)
    project_labels: dict[str, set[str]] = field(default_factory=dict)
    puts: list[str] = field(default_factory=list)
    tokens_seen: set[str] = field(default_factory=set)
    tokens_by_project: dict[str, set[str]] = field(default_factory=dict)
    drops_writes: bool = False
    fails_after_puts: int | None = None
    unreadable: set[str] = field(default_factory=set)
    on_put: Callable[[str], None] | None = None

    def add(
        self,
        kind: str,
        iid: int,
        *,
        author: str = BOT,
        labels: tuple[str, ...] = (),
        project: str = BILLINGAPI,
    ) -> str:
        url = f"https://gitlab.com/{project}/-/{kind}/{iid}"
        self.items[project, kind, iid] = {
            "iid": iid,
            "web_url": url,
            "author": {"username": author},
            "labels": list(labels),
            "state": "opened",
        }
        self.label(project, *labels)
        return url

    def label(self, project: str, *names: str) -> None:
        self.project_labels.setdefault(project, set()).update(names)

    def close(self, url: str) -> None:
        next(item for item in self.items.values() if item["web_url"] == url)["state"] = "closed"

    def client(self) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(lambda request: project_named(request) or self._handle(request))
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["PRIVATE-TOKEN"]
        self.tokens_seen.add(token)
        path = request.url.raw_path.decode().partition("?")[0]
        if path == "/api/v4/user":
            return httpx.Response(200, json={"id": 42, "username": BOT})
        if labelled := _LABELS.match(path):
            return self._labels(unquote(labelled["project"]), token)
        match = _ITEM.match(path)
        assert match, f"unexpected request {request.method} {request.url}"
        project, kind = unquote(match["project"]), match["kind"]
        self.tokens_by_project.setdefault(project, set()).add(token)
        if project in self.unreadable:
            return httpx.Response(404, json={"message": "404 Project Not Found"})
        if match["iid"] is None:
            return httpx.Response(200, json=self._listed(project, kind, parse_qs(request.url.query.decode())))
        item = self.items[project, kind, int(match["iid"])]
        if request.method == "PUT" and not self.drops_writes:
            if self.fails_after_puts is not None and len(self.puts) >= self.fails_after_puts:
                return httpx.Response(500, json={"message": "500 Internal Server Error"})
            self.puts.append(item["web_url"])
            changes = json.loads(request.content)
            removed = changes.get("remove_labels", "").split(",")
            added = [label for label in changes.get("add_labels", "").split(",") if label]
            item["labels"] = [*(label for label in item["labels"] if label not in removed), *added]
            if self.on_put:
                self.on_put(item["web_url"])
        return httpx.Response(200, json=item)

    def _listed(self, project: str, kind: str, query: dict[str, list[str]]) -> list[dict]:
        state = query.get("state", ["all"])[0]
        wanted = set(query.get("labels", [""])[0].split(",")) - {""}
        return [
            item
            for (owner, listed_kind, _), item in self.items.items()
            if (owner, listed_kind) == (project, kind)
            and state in {"all", item["state"]}
            and wanted <= set(item["labels"])
        ]

    def _labels(self, project: str, token: str) -> httpx.Response:
        self.tokens_by_project.setdefault(project, set()).add(token)
        return httpx.Response(200, json=[{"name": name} for name in sorted(self.project_labels.get(project, ()))])
