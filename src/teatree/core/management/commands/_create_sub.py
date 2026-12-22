"""The body of ``t3 <overlay> ticket create-sub``: a child work item opened under its parent, as a person's request.

Kept out of the cap-bound ``ticket.py``, which mounts the verb and hands its flags here.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict

from teatree.core import overlay_loader
from teatree.core.issue_writes.issue_origin import asked_by_the_caller
from teatree.core.send_proxy import forge_from_url, route_forge_write
from teatree.utils.url_slug import project_slug_from_ref

_ACTION = "ticket_create_sub"


class CreateSubResult(TypedDict, total=False):
    parent_url: str
    child_iid: int
    child_url: str
    error: str


@dataclass(frozen=True, slots=True)
class SubItem:
    parent: str
    title: str
    body: str
    labels: list[str]
    child_type: str

    def routed(self) -> "SubItem":
        """Title, body and labels through the forge-write seam the ``comment`` verb and the MCP issue tool use.

        A label rides the scrub too, because a forge creates a missing label.
        """
        forge, repo = forge_from_url(self.parent), project_slug_from_ref(self.parent)

        def scrubbed(text: str) -> str:
            return route_forge_write(forge=forge, repo=repo, text=text, action=_ACTION, target=self.parent)

        return SubItem(
            self.parent,
            scrubbed(self.title),
            scrubbed(self.body),
            [scrubbed(label) for label in self.labels],
            self.child_type,
        )


def create_sub_item(item: SubItem, write: Callable[[str], None]) -> CreateSubResult:
    """Open *item* under its parent on the first overlay whose code host resolves the parent's URL.

    Run by a registered admin outside any agent run, or by a run an admin asked for, the child is that request;
    otherwise it is the factory's own, which the deployment may keep from opening.
    """
    from teatree.backends.loader import get_code_host_for_url

    routed = item.routed()
    for overlay in overlay_loader.get_all_overlays().values():
        host = get_code_host_for_url(overlay, routed.parent)
        if host is None:
            continue
        with asked_by_the_caller():
            raw = host.create_sub_issue(
                parent_url=routed.parent,
                title=routed.title,
                body=routed.body,
                labels=routed.labels,
                child_type=routed.child_type,
            )
        error = raw.get("error") if isinstance(raw, dict) else None
        if error:
            write(f"  failed: {error}")
            return {"error": str(error)}
        child_iid = raw.get("iid") if isinstance(raw, dict) else None
        child_url = raw.get("web_url") if isinstance(raw, dict) else None
        child_url = str(child_url) if isinstance(child_url, str) else ""
        write(f"  created #{child_iid} {child_url}")
        return {
            "parent_url": routed.parent,
            "child_iid": child_iid if isinstance(child_iid, int) else 0,
            "child_url": child_url,
        }
    return {"error": f"No code host could be resolved for {routed.parent}"}
