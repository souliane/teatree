"""Whether a factory smoke run is open: one answer for ``t3 teatree smoke`` and the dashboard button."""

from django.core.management.base import CommandError

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.forge_host_factory import code_host_serving
from teatree.core.intake.forge_payload import web_url_of
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import declared_repos
from teatree.smoke.smoke_ticket import open_runs


def factory_host() -> CodeHostBackend:
    if not (project := declared_repos().factory_project):
        msg = "the repos setting names no teatree repository of this instance (instance.factory_repo), so set it first"
        raise CommandError(msg)
    host = code_host_serving(project, FACTORY_OVERLAY)
    if host is None:
        msg = "no code host resolves for the factory overlay, so no smoke issue can be read or filed"
        raise CommandError(msg)
    return host


def open_run_url(host: CodeHostBackend) -> str:
    """The link of the open smoke run, or "" when none is open."""
    runs = open_runs(host)
    return web_url_of(runs[0]) if runs else ""


def start_refusal(host: CodeHostBackend | None = None) -> str:
    """Why a smoke start must not run now, or "" when it may."""
    url = open_run_url(host or factory_host())
    return f"a smoke run is already open: {url}" if url else ""
