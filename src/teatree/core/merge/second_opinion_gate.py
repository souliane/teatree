from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.core import overlay_loader
from teatree.core.merge.errors import MergePreconditionError

if TYPE_CHECKING:
    from teatree.core.models import MergeClear
    from teatree.core.overlay import OverlayBase


def registered_overlays() -> list["OverlayBase"]:
    try:
        return list(overlay_loader.get_all_overlays().values())
    except ImproperlyConfigured as exc:
        msg = "the overlay registry is unreadable, so the second opinion cannot be judged"
        raise MergePreconditionError(msg) from exc


def assert_second_opinion_before_merge(
    overlays: list["OverlayBase"], *, clear: "MergeClear", slug: str, head: str
) -> None:
    second_opinion = next(filter(None, (overlay.second_opinion for overlay in overlays)), None)
    if second_opinion is not None:
        second_opinion.assert_before_merge(clear=clear, slug=slug, head=head)
