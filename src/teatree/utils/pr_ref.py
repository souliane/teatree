"""The canonical PR/MR reference value object: repo slug, PR/MR number, forge kind.

One frozen ``(slug, pr_id, host_kind)`` triple, plus the host it was read from, shared by every layer that names a
PR/MR — the URL parser (:func:`teatree.utils.url_slug.pr_ref_from_url`), the forge
classifier (:mod:`teatree.url_classify`), and the merge chokepoint's live-forge
queries (:class:`teatree.core.merge.ci_rollup.CodeHostQuery`). Bundling the three
into one object is what lets the merge layer drop the ``slug, pr_id, *, host_kind``
triple that used to thread through every ``fetch_*`` delegator.

``pr_id`` is the forge-agnostic name for the PR/MR number: a GitLab merge-request IID
is the same field to every caller, and it matches the ``pr_id`` keyword the
:class:`~teatree.core.backend_protocols.CodeHostBackend` merge RPCs already take.
``host_kind`` names the forge the reference was recognised on; only ``"gitlab"`` has a
transport.
"""

from dataclasses import dataclass, field

from teatree.utils.forge import FORGE_HOSTS, GITLAB_API_URL
from teatree.utils.git_remote import host_from_remote
from teatree.utils.gitlab_project_path import canonical_project_path

_HEAD_REF_BY_HOST = {"github": "refs/pull/{}/head", "gitlab": "refs/merge-requests/{}/head"}


def configured_forge_host(host_kind: str, gitlab_url: str) -> str:
    """The network host an overlay reads *host_kind* on; ``""`` for an unknown forge."""
    if host_kind == "gitlab":
        return host_from_remote(gitlab_url or GITLAB_API_URL)
    return FORGE_HOSTS.get(host_kind, "")


@dataclass(frozen=True, slots=True)
class PrRef:
    """A parsed PR/MR reference: repo slug, PR/MR number, and forge transport kind."""

    slug: str
    pr_id: int
    host_kind: str = "gitlab"
    #: The forge's network host when the reference was read from a URL.
    host: str = field(default="", compare=False)
    authority: str = field(default="", compare=False)

    @property
    def short(self) -> str:
        return f"{self.slug}!{self.pr_id}"

    @property
    def head_ref(self) -> str:
        """The read-only ref its forge publishes the head under, or ``""`` for an unknown forge."""
        return _HEAD_REF_BY_HOST.get(self.host_kind, "").format(self.pr_id)

    def matches_configured_host(self, gitlab_url: str) -> bool:
        return bool(self.host and self.host == configured_forge_host(self.host_kind, gitlab_url))

    def same_pr(self, other: "PrRef") -> bool:
        """The one test of "the same PR": number, project, forge and host; a blank one on either side proves nothing."""
        return (
            self.pr_id == other.pr_id
            and project_key(self.slug) == project_key(other.slug)
            and _agree(self.host_kind, other.host_kind)
            and _agree(self.host.casefold(), other.host.casefold())
        )

    def same_target(self, other: "PrRef | None") -> bool:
        return other is not None and bool(self.authority) and self.authority == other.authority and self.same_pr(other)


def project_key(slug: str) -> str:
    """One key for a project on any forge: its canonical path where the slug reads as one, else the slug casefolded."""
    stripped = slug.strip()
    return canonical_project_path(stripped) or stripped.casefold()


def _agree(mine: str, theirs: str) -> bool:
    return mine == theirs or not mine or not theirs
