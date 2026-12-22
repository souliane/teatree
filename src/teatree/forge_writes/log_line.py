import logging
from typing import Final

from teatree.core.backend_factory import messaging_from_overlay
from teatree.forge_writes.limits import WriteLimits
from teatree.forge_writes.log_text import WriteLine, forge_write_line
from teatree.ops.models import ForgeWrite
from teatree.seam_default.credentials import FACTORY_OVERLAY

logger = logging.getLogger(__name__)

_DRAIN_LIMIT: Final = 10


def line_of(row: ForgeWrite) -> str:
    return forge_write_line(
        WriteLine(
            kind=row.kind,
            project=row.project_path or str(row.project_id or "no project"),
            account=row.account if row.identity_kind else "",
            url=row.url,
            run_id=row.run_id,
            status=row.status,
            reason=row.reason if row.status == ForgeWrite.Status.REFUSED else "",
        )
    )


def _would_post_as_the_owner(backend: object, channel: str) -> bool:
    owner_token = getattr(backend, "user_token", "")
    resolve = getattr(backend, "resolve_channel_token", None)
    return bool(owner_token) and callable(resolve) and resolve(channel) == owner_token


def post_text(text: str, limits: WriteLimits) -> bool:
    if not limits.log_destination:
        return False
    try:
        backend = messaging_from_overlay(overlay_name=FACTORY_OVERLAY)
        if backend is None:
            return False
        if _would_post_as_the_owner(backend, limits.log_destination):
            logger.warning(
                "forge write log: %s routes through the owner's token, so nothing is posted", limits.log_destination
            )
            return False
        response = backend.post_message(channel=limits.log_destination, text=text)
    except Exception:
        logger.warning("forge write log: the post to %s failed", limits.log_destination, exc_info=True)
        return False
    return bool(response.get("ok")) and bool(response.get("ts"))


def announce(row: ForgeWrite, limits: WriteLimits) -> None:
    if not limits.log_destination:
        return
    try:
        if not _deliver(row, limits):
            return
        for pending in ForgeWrite.objects.unlogged().exclude(pk=row.pk)[:_DRAIN_LIMIT]:
            if not _deliver(pending, limits):
                return
    except Exception:
        logger.warning("forge write log: could not announce %s", row, exc_info=True)


def _deliver(row: ForgeWrite, limits: WriteLimits) -> bool:
    if not ForgeWrite.objects.claim_log(row):
        return True
    if post_text(line_of(row), limits):
        return True
    ForgeWrite.objects.release_log(row)
    return False
