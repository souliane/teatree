"""The forge-probed visibility of a repository target: a repository the probe does not prove private is public."""

from collections.abc import Callable
from typing import Protocol
from urllib.parse import urlsplit


class _VisibilityOps(Protocol):
    """Slug and probe functions supplied by the visibility module."""

    @property
    def slug_for_remote_url(self) -> Callable[[str], str]: ...

    @property
    def forge_qualified_slug(self) -> Callable[[str, str], str]: ...

    @property
    def slug_visibility(self) -> Callable[[str], str | None]: ...


def private_repo_visibility(slug: str, *, forge: str = "", ops: _VisibilityOps) -> str | None:
    """The forge's visibility answer for *slug*, ``None`` when the probe cannot answer or the slug names no host."""
    qualified = qualified_repo_slug(slug, forge, ops=ops)
    if not qualified or "." not in qualified.split("/", 1)[0]:
        return None
    return ops.slug_visibility(qualified)


def qualified_repo_slug(ref: str, forge: str = "", *, ops: _VisibilityOps) -> str:
    """Preserve a target's URL host and reduce issue/PR URLs to their repo."""
    if ref.startswith(("http://", "https://")):
        from teatree.utils.url_slug import project_slug_from_ref

        if project := project_slug_from_ref(ref):
            parsed = urlsplit(ref)
            return f"{parsed.hostname}/{project}" if parsed.hostname else ""
    return ops.forge_qualified_slug(ops.slug_for_remote_url(ref), forge)
