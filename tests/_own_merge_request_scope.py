"""The owner's merge request as the take sees it: their alias registered, its repository declared, its listing raw."""

from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import patch

from teatree.core import overlay_loader
from teatree.types import RawAPIDict
from tests._owner_aliases import register_owner_aliases

OWNER_LOGIN = "owner-login"


class DeclaredRepositories:
    """The overlay's declared repositories; empty ``names`` leaves the merge request's repository undeclared."""

    def __init__(self, slug: str) -> None:
        self.paths = {slug.rsplit("/", 1)[-1]: slug}
        self.names = list(self.paths)

    def repo_project_paths(self) -> dict[str, str]:
        return self.paths

    def get_workspace_repos(self) -> list[str]:
        return self.names


def owners_listing(*, branch: str, head: str) -> RawAPIDict:
    return {
        "author": {"username": OWNER_LOGIN},
        "source_branch": branch,
        "source_project_id": 1,
        "target_project_id": 1,
        "sha": head,
    }


@contextmanager
def owners_merge_requests_in_scope(
    slug: str, *, overlay: str = "t3-teatree", owner_alias: bool = True
) -> Generator[DeclaredRepositories]:
    if owner_alias:
        register_owner_aliases(OWNER_LOGIN)
    declared = DeclaredRepositories(slug)
    inferred = overlay_loader.infer_overlay_for_url
    with (
        patch.object(
            overlay_loader,
            "infer_overlay_for_url",
            side_effect=lambda url: overlay if f"/{slug}/" in url else inferred(url),
        ),
        patch("teatree.core.intake.ticket_repos.get_overlay_for_ticket", return_value=declared),
        patch("teatree.core.modelkit.project_repo_identity.get_resolver", return_value=lambda _ticket: declared.paths),
    ):
        yield declared
