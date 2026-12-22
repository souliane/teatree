"""Which repository a smoke run of the factory works in: the factory's own declared repository, and only it."""

from teatree.config.repos_row import RepoRow, readable_declared_row
from teatree.core.intake.ticket_repos import record_ticket_repos
from teatree.core.modelkit.project_repo_identity import ProjectRepoIdentity
from teatree.core.models import Ticket
from teatree.core.models.ticket_start_record import StartSource, start_approval
from teatree.core.worktree.dev_repo import issue_url_slug
from teatree.utils.gitlab_project_path import canonical_project_path


def is_smoke_run(ticket: Ticket) -> bool:
    return (start_approval(ticket) or {}).get("source") == StartSource.SMOKE_RUN


def smoke_repository(ticket: Ticket) -> tuple[RepoRow, ProjectRepoIdentity] | None:
    factory = readable_declared_row().factory_repo_row
    if factory is None or canonical_project_path(issue_url_slug(ticket.issue_url)) != factory.canonical_path:
        return None
    identity = ProjectRepoIdentity({factory.name: factory.canonical_path})
    recorded = [canonical_project_path(identity.declared(name)) for name in ticket.repos or []]
    if recorded and recorded != [factory.canonical_path]:
        return None
    return factory, identity


def bind_smoke_repository(ticket: Ticket) -> bool:
    if (verified := smoke_repository(ticket)) is None:
        return False
    factory, _ = verified
    record_ticket_repos(ticket, (factory.name,))
    return True
