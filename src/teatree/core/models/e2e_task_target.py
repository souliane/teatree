import json
import re
from dataclasses import dataclass
from typing import Self

from teatree.core.modelkit.phases import MERGE_FIX_ROUND_MARKER, normalize_phase
from teatree.core.models.plan_only_delta import only_test_plans_changed
from teatree.git_sha import is_commit_prefix

_SPEC_LABEL = "Specs required at this head"
_TARGET = re.compile(rf"\(head ([a-f0-9]{{12,40}})(?:, request (\d+), checkout (\d+))?\)(?:\n{_SPEC_LABEL}: ([^\n]+))?")
REPAIR_PREFIX = f"{MERGE_FIX_ROUND_MARKER} Make the changed E2E specs runnable"


def _read_specs(raw: str | None) -> tuple[str, ...] | None:
    if raw is None:
        return None
    try:
        items: object = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list):
        return None
    specs = tuple(item for item in items if isinstance(item, str) and item)
    return specs if len(specs) == len(items) else None


@dataclass(frozen=True, slots=True)
class E2eTaskTarget:
    head: str
    request_id: int = 0
    checkout_id: int = 0
    required_specs: tuple[str, ...] | None = None

    @classmethod
    def read(cls, phase: str, reason: str) -> Self | None:
        canonical = normalize_phase(phase)
        repair = canonical == "coding" and reason.startswith(REPAIR_PREFIX)
        if (canonical != "e2e" and not repair) or (match := _TARGET.search(reason)) is None:
            return None
        head, request, checkout, specs = match.groups()
        if repair and not (request and checkout):
            return None
        return cls(head, int(request or 0), int(checkout or 0), _read_specs(specs))

    @property
    def marker(self) -> str:
        scope = f", request {self.request_id}, checkout {self.checkout_id}" if self.checkout_id else ""
        specs = "" if self.required_specs is None else f"\n{_SPEC_LABEL}: {json.dumps(self.required_specs)}"
        return f"(head {self.head}{scope}){specs}"

    def names_head(self, head: str) -> bool:
        return is_commit_prefix(self.head, head)

    def matches(self, other: Self | None) -> bool:
        return (
            other is not None
            and (other.request_id, other.checkout_id) == (self.request_id, self.checkout_id)
            and other.names_head(self.head)
        )

    def specs_at(self, path: str, head: str, local: tuple[str, ...] = ()) -> tuple[str, ...] | None:
        """The specs a run at *head* names: the published list, joined by the *local* diff's past a code change."""
        if self.required_specs is None:
            return None
        if self.names_head(head) or (path and only_test_plans_changed(path, self.head, head)):
            return self.required_specs
        return tuple(dict.fromkeys((*self.required_specs, *local)))
