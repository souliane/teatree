"""How a review-assignment bot hands a merge request over: its line in the thread names repository and number.

The bot's Slack app id, the line it writes and the forge group of an undeclared repository are the instance's:
``review_handover`` in its entry of the overlays registry, with the keys ``app_id``, ``line`` (a regular expression
with the groups ``repo`` and ``iid``) and ``group``.
"""

import re
from collections.abc import Mapping, Sequence

from teatree.forge_client.trusted_forge import UntrustedForgeHostError, trusted_forge_base
from teatree.seam_default.repos import declared_repos
from teatree.types import RawAPIDict
from teatree.utils.url_slug import pr_ref_from_url


def handed_over_link(reply: RawAPIDict, urls: Sequence[str], handover: Mapping[str, str]) -> str:
    """The link among *urls* that the bot's *reply* names, on the configured forge and project path, or ``""``."""
    app_id, line = handover.get("app_id", ""), handover.get("line", "")
    if not app_id or not line or reply.get("app_id") != app_id:
        return ""
    if (match := re.search(line, str(reply.get("text", "")))) is None:
        return ""
    # A repository the instance does not declare is expected directly in its group.
    path = declared_repos().project_path_by_name.get(match["repo"], f"{handover.get('group', '')}{match['repo']}")
    return next((url for url in urls if _is_request(url, path, int(match["iid"]))), "")


def _is_request(url: str, path: str, iid: int) -> bool:
    try:
        trusted_forge_base(url)
    except UntrustedForgeHostError:
        return False
    ref = pr_ref_from_url(url)
    return ref is not None and (ref.slug, ref.pr_id) == (path, iid)
