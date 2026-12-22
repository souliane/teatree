from datetime import datetime
from urllib.parse import urlparse

from teatree.core.models import PullRequest, Ticket
from teatree.core.overlay_loader import get_all_overlays
from teatree.utils.forge import forge_from_remote
from teatree.utils.url_slug import pr_ref_from_url, slug_from_issue_or_pr_url


def always_followed_gitlab_projects(*, overlay: str = "") -> frozenset[str]:
    """The GitLab projects an overlay follows whether or not a merge request there is followed."""
    followed: set[str] = set()
    for name, registered in get_all_overlays().items():
        if (not overlay or name == overlay) and (declared := registered.always_followed_gitlab_projects) is not None:
            followed.update(declared())
    return frozenset(followed)


def _always_followed(forge: str, overlay: str) -> frozenset[str]:
    return always_followed_gitlab_projects(overlay=overlay) if forge == "gitlab" else frozenset()


def tracked_projects(forge: str, *, overlay: str = "") -> dict[str, datetime | None]:
    """Each *forge* project we follow, with when its oldest followed request row was confirmed.

    A request is followed when we deliver it (a live row) or review it (a reviewer ticket); a project an overlay
    always follows is listed with no date when no request of ours is in it.
    """
    own = PullRequest.objects.live()
    reviewed = Ticket.objects.filter(role=Ticket.Role.REVIEWER).exclude(issue_url="")
    if overlay:
        own, reviewed = own.filter(overlay=overlay), reviewed.filter(overlay=overlay)
    since: dict[str, datetime | None] = {}
    for url, confirmed in [
        *own.values_list("url", "create_verified_at"),
        *((url, None) for url in reviewed.values_list("issue_url", flat=True)),
    ]:
        if (ref := pr_ref_from_url(url)) is not None and ref.host_kind == forge:
            known = [moment for moment in (since.get(ref.slug), confirmed) if moment is not None]
            since[ref.slug] = min(known, default=None)
    for slug in _always_followed(forge, overlay):
        since.setdefault(slug, None)
    return dict(sorted(since.items()))


def _issue_forge(url: str) -> str:
    """GitLab's issue paths carry ``/-/`` on any host; GitHub's are known by their host."""
    return "gitlab" if "/-/" in urlparse(url).path else ("github" if forge_from_remote(url) == "github" else "")


def tracked_issue_projects(forge: str, *, overlay: str = "") -> dict[str, datetime | None]:
    """Each *forge* project holding an issue of an open author ticket, and every project an overlay always follows."""
    tickets = Ticket.objects.filter(role=Ticket.Role.AUTHOR).exclude(state__in=Ticket.in_flight_excluded_states())
    if overlay:
        tickets = tickets.filter(overlay=overlay)
    projects: dict[str, datetime | None] = {}
    for url in tickets.exclude(issue_url="").values_list("issue_url", flat=True):
        if _issue_forge(url) == forge and (slug := slug_from_issue_or_pr_url(urlparse(url).path)):
            projects[slug] = None
    for slug in _always_followed(forge, overlay):
        projects.setdefault(slug, None)
    return dict(sorted(projects.items()))


def followed_gitlab_jobs(*, overlay: str = "") -> dict[str, frozenset[str]]:
    """Per GitLab project, the default-branch job names an overlay reacts to; every overlay's when none is named."""
    followed: dict[str, frozenset[str]] = {}
    for name, registered in get_all_overlays().items():
        if (not overlay or name == overlay) and (declared := registered.replayed_jobs) is not None:
            for slug, names in declared().items():
                followed[slug] = followed.get(slug, frozenset()) | names
    return followed
