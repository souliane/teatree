"""An in-memory GitHub REST and GraphQL API served through the pooled forge session, so no test opens a socket."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from unittest.mock import patch

import httpx

from teatree.utils.forge_http import ForgeConnections, ForgeSession

TOKEN = "gh-test-token"
type GraphqlAnswer = Callable[[str, dict[str, object]], object]


@dataclass
class FakeGitHub:
    """REST answers keyed by ``"<METHOD> <path?query>"``; GraphQL answered by one callable over (query, variables)."""

    rest: dict[str, httpx.Response] = field(default_factory=dict)
    graphql: GraphqlAnswer = lambda _query, _variables: {"data": {}}
    requests: list[httpx.Request] = field(default_factory=list)
    #: The bearer every request must carry; ``None`` accepts any, for a JWT signed at test time.
    bearer: str | None = TOKEN

    def answer(
        self, method: str, target: str, payload: object, *, status: int = 200, headers: dict[str, str] | None = None
    ) -> None:
        self.rest[f"{method} {target}"] = httpx.Response(status, json=payload, headers=headers)

    @property
    def targets(self) -> list[str]:
        return [f"{request.method} {request.url.raw_path.decode()}" for request in self.requests]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert self.bearer is None or request.headers["Authorization"] == f"Bearer {self.bearer}"
        if request.url.path == "/graphql":
            body = json.loads(request.content)
            return httpx.Response(200, json=self.graphql(body["query"], body.get("variables") or {}))
        key = f"{request.method} {request.url.raw_path.decode()}"
        return self.rest.get(key) or httpx.Response(404, json={"message": "Not Found"})

    @contextmanager
    def serving(self) -> Iterator["FakeGitHub"]:
        client = httpx.Client(transport=httpx.MockTransport(self._handle))
        session = ForgeSession(ForgeConnections(max_connections=1, sleep=lambda _seconds: None), client)
        with patch("teatree.backends.github.api.client_for_url", return_value=session):
            yield self
