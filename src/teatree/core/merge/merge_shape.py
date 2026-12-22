from typing import TYPE_CHECKING

from teatree.core.backend_protocols import changed_paths_unavailable
from teatree.core.merge.errors import MergePreconditionError

if TYPE_CHECKING:
    from teatree.core.models import MergeClear


def undecidable_shape(slug: str, pr_id: int) -> MergePreconditionError:
    return MergePreconditionError(
        f"cannot decide the merge shape of {slug}!{pr_id}: its changed paths could not be read"
    )


def assert_squash_allowed(paths: list[str], *, slug: str, pr_id: int) -> None:
    if not paths or changed_paths_unavailable(paths):
        raise undecidable_shape(slug, pr_id)


def resolve_squash(clear: "MergeClear", *, requested: bool | None) -> bool:
    """Whether the merge squashes: ``None`` leaves it to the diff, ``False`` always lands a merge commit."""
    if requested is False:
        return False
    if clear.substrate_paths_indeterminate:
        raise undecidable_shape(clear.slug, clear.pr_id)
    return True
