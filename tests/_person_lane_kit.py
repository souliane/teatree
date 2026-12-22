"""A person's own GitLab token as the forge answers it, and that token as the writer's mounted secret serves it."""

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from tests._owner_verb_kit import APPROVED_AT, CountingForge

PERSON = "a-person"
PERSON_TOKEN = "person-canary-token-9d2e"
CONTAINER = "factory-user-gitlab-a-person"


@dataclass
class PersonForge(CountingForge):
    scopes: tuple[str, ...] = ("api", "read_repository", "write_repository")
    drops_answers: bool = False

    def get(self, url: str, *, headers: dict[str, str], **extra: object) -> httpx.Response:
        if headers.get("PRIVATE-TOKEN") == PERSON_TOKEN and url.endswith(("/user", "/personal_access_tokens/self")):
            self.reads.append((url, PERSON_TOKEN))
            own = {"scopes": list(self.scopes), "user_id": 72, "expires_at": "2099-01-01"}
            body = {"id": 72, "username": PERSON} if url.endswith("/user") else own
            return httpx.Response(200, json=body, request=httpx.Request("GET", url))
        return super().get(url, headers=headers, **extra)

    def request(
        self, method: str, url: str, *, headers: dict[str, str], json: object = None, **extra: object
    ) -> httpx.Response:
        response = super().request(method, url, headers=headers, json=json, **extra)
        if url.endswith("/approve") and self.approvers:
            self.approvers[-1] = (PERSON, APPROVED_AT)
        if self.drops_answers:
            raise httpx.ReadTimeout(url)
        return response


def person_secret(answers: list[str | Exception]) -> tuple[Callable[[str], str], list[str]]:
    asked: list[str] = []

    def fetch(name: str) -> str:
        asked.append(name)
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return fetch, asked
