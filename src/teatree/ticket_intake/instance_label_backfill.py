"""The unmarked owner's box label on the bot's open merge requests and issues filed before boxes marked them."""

from dataclasses import dataclass

import httpx

from teatree.core.intake.label_admission import payload_labels
from teatree.core.overlay import OverlayConfig
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.forge_client.gitlab_issues import GitLabIssues
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.source_activity.actors import username
from teatree.ticket_intake.factory_instance import FactoryInstance, box_markers, unmarked_owner, valid_box_name
from teatree.types import RawAPIDict
from teatree.utils.git_remote import gitlab_remote

KINDS = ("merge_requests", "issues")


@dataclass(frozen=True, slots=True)
class Unmarked:
    project: str
    kind: str
    iid: int
    url: str


def _unmarked(project: str, kind: str, item: RawAPIDict, bots: frozenset[str]) -> Unmarked | None:
    iid, url = item.get("iid"), str(item.get("web_url") or "")
    if not isinstance(iid, int) or username(item.get("author")).casefold() not in bots:
        return None
    return None if box_markers(payload_labels(item)) else Unmarked(project, kind, iid, url)


@dataclass(slots=True)
class InstanceLabelBackfill:
    config: OverlayConfig
    client: httpx.Client | None = None

    @property
    def label(self) -> str:
        if not valid_box_name(owner := unmarked_owner(self.config)):
            msg = f"factory_unmarked_owner {owner!r} is not a box name, so there is no label to put on"
            raise ValueError(msg)
        return FactoryInstance.label_of(owner)

    def run(self, *, apply: bool) -> list[Unmarked]:
        label = self.label
        found: list[Unmarked] = []
        for project in sorted(bot_authored_slugs()):
            forge = GitLabIssues.authoring(self.config, project, purpose="instance-labels", client=self.client)
            bots = frozenset(login.casefold() for login in declared_identities_for_url(gitlab_remote(project)))
            for kind in KINDS:
                for item in forge.opened(project, kind):
                    if (unmarked := _unmarked(project, kind, item, bots)) is None:
                        continue
                    found.append(unmarked)
                    if apply and label not in payload_labels(
                        forge.update(project, unmarked.iid, {"add_labels": label}, kind=kind)
                    ):
                        msg = f"GitLab did not confirm {label} on {unmarked.url}"
                        raise ValueError(msg)
        return found
