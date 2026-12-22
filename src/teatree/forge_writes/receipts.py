import logging
import re
from datetime import timedelta

from django.utils import timezone

from teatree.forge_writes.guard import run_id
from teatree.forge_writes.limits import WriteLimits
from teatree.forge_writes.log_line import post_text
from teatree.ops.models import ForgeWrite
from teatree.utils.slack_links import SlackMessage

logger = logging.getLogger(__name__)

_WINDOW = timedelta(minutes=2)
_KEY_PREFIX = "on_behalf_post:"
_REACTION_ACTION = re.compile(r"(?:^|:)[a-z_]*react[a-z_]*(?::[^:]+)?$")
_ACTION_NAME = re.compile(r"[a-z_]+")
_CORE_OPENING = re.compile(
    r"\APosted (?:under your identity|by the factory bot) to (?P<place>[^\n]*)\n(?:\[[^\]\n]*\]\([^)\n]*\)\n)?"
)
_LINK = re.compile(r"<https?://[^>]*>|https?://\S+")
_SUMMARY_LIMIT = 80


def _names_of(row: ForgeWrite) -> set[str]:
    sigil = "!" if row.item_kind == "mr" else "#"
    segments = ("merge_requests",) if row.item_kind == "mr" else ("issues", "work_items")
    names = {row.url, row.url.split("#", 1)[0]}
    if row.project_path and row.item_iid:
        names |= {f"{row.project_path}{sigil}{row.item_iid}"}
        names |= {f"{row.project_path}/-/{segment}/{row.item_iid}" for segment in segments}
    return {name for name in names if name}


def already_logged(*, target: str, artifact_url: str) -> bool:
    text = f"{target} {artifact_url}"
    recent = ForgeWrite.objects.filter(
        status=ForgeWrite.Status.LANDED, run_id=run_id(), created_at__gte=timezone.now() - _WINDOW
    )
    return any(name in text for row in recent for name in _names_of(row))


def is_reaction(key: str, artifact_url: str) -> bool:
    """Whether the receipt key ``on_behalf_post:<target>:<action>:<artifact_url>`` names a reaction action."""
    action = key.removeprefix(_KEY_PREFIX).removesuffix(f":{artifact_url}")
    return _REACTION_ACTION.search(action) is not None


def action_of(key: str, artifact_url: str) -> str:
    """The action in the receipt key ``on_behalf_post:<target>:<action>:<artifact_url>``, ``post`` when unreadable."""
    action = key.removeprefix(_KEY_PREFIX).removesuffix(f":{artifact_url}").rsplit(":", 1)[-1]
    return action if _ACTION_NAME.fullmatch(action) else "post"


def _clip(text: str) -> str:
    flat = " ".join(text.split())
    end = _SUMMARY_LIMIT
    for link in _LINK.finditer(flat):
        if link.start() < end < link.end():
            end = link.end()
    return flat[:end]


def _line(*, action: str, artifact_url: str, summary: str, message: SlackMessage | None) -> str:
    linked = [message.mrkdwn] if message else []
    if action == "reacted":
        reaction = " ".join(_CORE_OPENING.sub("", summary).split())[:80]
        place = "" if artifact_url in reaction else f" on {artifact_url}"
        return " · ".join([f"on-behalf reacted {reaction}{place}", *linked, f"run {run_id()}"])
    opening = _CORE_OPENING.match(summary)
    place, said = (opening["place"].removesuffix("."), summary[opening.end() :]) if opening else (artifact_url, summary)
    parts = [f"on-behalf {action} to {place}"]
    if artifact_url not in place and not (message and artifact_url == message.permalink):
        parts.append(artifact_url)
    if said.strip():
        parts.append(_clip(said))
    return " · ".join([*parts, *linked, f"run {run_id()}"])


def log_receipt(
    *, target: str, action: str, artifact_url: str, summary: str, message: SlackMessage | None = None
) -> None:
    try:
        if already_logged(target=target, artifact_url=artifact_url):
            return
        text = _line(action=action, artifact_url=artifact_url, summary=summary, message=message)
        if not post_text(text, WriteLimits.current()):
            logger.warning("forge write log: receipt not posted: %s", text)
    except Exception:
        logger.warning("forge write log: receipt failed for %s", artifact_url, exc_info=True)
