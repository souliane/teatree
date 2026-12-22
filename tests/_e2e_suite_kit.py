"""An invented shop's e2e suite: its tenant rules, its list of shops and the forge answers that serve them."""

import base64
import json
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import httpx

SUITE = "example-client"
SUITE_PROJECT = "example-group/example-client"
SUITE_BRANCH = "master"
SHOPS_PATH = "e2e/support/shops.ts"
LEGACY_USER = "shared-shopper@example.test"
SHOPS_TS = """\
import { shopLogin } from "./login";

export const SHOPS = {
  acme: shopLogin("acme"),
  globex: shopLogin("globex"),
  initech: shopLogin("initech"),
  hooli: shopLogin("hooli"),
  stark: shopLogin("stark"),
  starkoutlet: shopLogin("starkoutlet"),
};
"""
TENANT_TABLE: dict[str, object] = {
    "customer_label": "Shop: ",
    "default_customer": "acme",
    "customers_file": SHOPS_PATH,
    "customers_pattern": r"(?m)^ {2}(?P<customer>\w+): shopLogin\(",
    "brands": {"stark": ["starkoutlet"]},
    "app_paths": r"^(?:apps|packages)/(?P<app>storefront|backoffice)/",
    "default_app": "storefront",
    "served_apps": ["storefront", "backoffice"],
}


def issue(labels: tuple[str, ...] = (), title: str = "a change", description: str = "") -> dict[str, object]:
    return {"labels": list(labels), "title": title, "description": description}


class FakeForge:
    """The forge's HTTP answers to the worker's own reads: its identity checks, the issue and the list of shops."""

    def __init__(self, answered: dict[str, object] | None) -> None:
        self.issue, self.suite_file, self.asked = answered, SHOPS_TS, list[str]()

    def get(self, url: str, **_kwargs: object) -> httpx.Response:
        body = {"id": 71, "username": "factory-bot"} if url.endswith("/user") else {"access_level": 30}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    @contextmanager
    def stream(self, method: str, url: str, **_kwargs: object) -> Iterator[httpx.Response]:
        parts = urlsplit(url)
        path = parts.path.split("/api/v4/", 1)[1]
        answered = self.answer(f"{path}?{parts.query}" if parts.query else path)
        status, body = (502, {"message": "502 Bad Gateway"}) if answered is None else (200, answered)
        yield httpx.Response(status, json=body, request=httpx.Request(method, url))

    def answer(self, api: str) -> dict[str, object] | None:
        """The issue or the list of shops *api* asks for, else ``None``."""
        self.asked.append(path := unquote(api))
        if "/issues/" in path:
            return self.issue
        if path != f"projects/{SUITE_PROJECT}/repository/files/{SHOPS_PATH}?ref={SUITE_BRANCH}":
            return None
        return {"encoding": "base64", "content": base64.b64encode(self.suite_file.encode()).decode()}

    def read_json(self, api: str, *, why: str) -> str:
        if (answered := self.answer(api)) is None:
            msg = f"502 Bad Gateway reading {api} for {why}"
            raise RuntimeError(msg)
        return json.dumps(answered)

    @contextmanager
    def served(self) -> Iterator[None]:
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=self.get),
            patch("teatree.forge_client.pool.api.stream", side_effect=self.stream),
        ):
            yield


@contextmanager
def suite_forge() -> Iterator[FakeForge]:
    """A forge that answers the suite's reads, its issue naming no shop until a test sets one."""
    forge = FakeForge(issue())
    with patch("teatree.forge_client.forge_read.read_json", side_effect=forge.read_json):
        yield forge
