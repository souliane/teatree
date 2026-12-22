"""The jobs of a merge request's head pipeline: the testing evidence judges them, a slot's e2e run downloads one."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote


@dataclass(frozen=True, slots=True)
class Job:
    id: int
    name: str
    status: str


class PipelineClient(Protocol):
    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> Sequence[Mapping[str, object]]: ...


def read_jobs(client: PipelineClient, slug: str, pipeline_id: int) -> list[Job]:
    rows = client.get_json_paginated(
        f"projects/{quote(slug, safe='')}/pipelines/{pipeline_id}/jobs?per_page=100", require_list=True
    )
    return [Job(id=int(str(row["id"])), name=str(row["name"]), status=str(row["status"])) for row in rows]
