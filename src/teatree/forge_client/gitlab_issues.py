from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self
from urllib.parse import quote, urlencode

import httpx

from teatree.core.overlay import OverlayConfig
from teatree.forge_client.gitlab_client import GITLAB_API, gitlab_get, gitlab_get_list, gitlab_request
from teatree.forge_identity import TokenHandle
from teatree.forge_writes.guard import PRESENCE_PURPOSE, ForgeWriteGuard
from teatree.utils.git_remote import gitlab_remote


@dataclass(frozen=True, slots=True)
class _IssueReads:
    token: str
    client: httpx.Client | None
    base_url: str = GITLAB_API

    def get_json(self, endpoint: str) -> dict | list:
        return gitlab_get(f"/{endpoint.lstrip('/')}", client=self.client, token=self.token)

    @staticmethod
    def clear_response_cache() -> None:
        return None


@dataclass(frozen=True, slots=True)
class GitLabIssues:
    """Issue and merge request reads and label/assignee writes under one explicit token, never the owner's."""

    token: str
    client: httpx.Client | None = None
    purpose: str = ""

    @staticmethod
    def authoring_token(config: OverlayConfig, project: str) -> str:
        if not (token := config.get_gitlab_token_for_remote(gitlab_remote(project))):
            msg = "no authoring credential resolves (gitlab_factory_bot_token)"
            raise ValueError(msg)
        return token

    @classmethod
    def authoring(
        cls, config: OverlayConfig, project: str, *, purpose: str, client: httpx.Client | None = None
    ) -> Self:
        return cls(token=cls.authoring_token(config, project), client=client, purpose=purpose)

    @classmethod
    def presence(cls, config: OverlayConfig, project: str, *, client: httpx.Client | None = None) -> Self:
        return cls.authoring(config, project, purpose=PRESENCE_PURPOSE, client=client)

    def opened(self, project: str, kind: str, *, label: str = "") -> list[dict]:
        query = urlencode({"state": "opened", "per_page": 100, **({"labels": label} if label else {})})
        return gitlab_get_list(
            f"/projects/{quote(project, safe='')}/{kind}?{query}", client=self.client, token=self.token
        )

    def label_names(self, project: str, *, search: str = "") -> list[str]:
        query = urlencode({"search": search, "include_ancestor_groups": "true"})
        labels = gitlab_get_list(
            f"/projects/{quote(project, safe='')}/labels?{query}", client=self.client, token=self.token
        )
        return [str(label["name"]) for label in labels if isinstance(label.get("name"), str)]

    def labelled(self, project: str, label: str) -> list[dict]:
        query = urlencode({"labels": label, "state": "all"})
        return gitlab_get_list(
            f"/projects/{quote(project, safe='')}/issues?{query}", client=self.client, token=self.token
        )

    def system_notes(self, project: str, iid: int) -> list[dict]:
        query = urlencode({"sort": "desc", "order_by": "created_at", "per_page": 100})
        notes = gitlab_get_list(
            f"/projects/{quote(project, safe='')}/issues/{iid}/notes?{query}", client=self.client, token=self.token
        )
        if not all(isinstance(note, dict) for note in notes):
            msg = "the issue notes are not a list of objects"
            raise TypeError(msg)
        return [note for note in notes if note.get("system") is True]

    def get(self, project: str, iid: int) -> dict:
        return dict(
            gitlab_get(f"/projects/{quote(project, safe='')}/issues/{iid}", client=self.client, token=self.token)
        )

    def label_events(self, project: str, iid: int) -> list[dict]:
        events = gitlab_get_list(
            f"/projects/{quote(project, safe='')}/issues/{iid}/resource_label_events",
            client=self.client,
            token=self.token,
        )
        if not all(isinstance(event, dict) for event in events):
            msg = "the label events are not a list of objects"
            raise TypeError(msg)
        return events

    def update(self, project: str, iid: int, fields: Mapping[str, object], *, kind: str = "issues") -> dict:
        path = f"/projects/{quote(project, safe='')}/{kind}/{iid}"

        def send(payload: object) -> httpx.Response:
            body = dict(payload) if isinstance(payload, Mapping) else None
            return gitlab_request("PUT", path, client=self.client, token=self.token, body=body)

        guard = ForgeWriteGuard(
            _IssueReads(self.token, self.client), purpose=self.purpose, bound_to=TokenHandle(self.token)
        )
        response = guard.write("PUT", path, fields, send)
        response.raise_for_status()
        return dict(response.json())
