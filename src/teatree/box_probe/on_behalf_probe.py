"""Whether an admin's Slack order still reaches a post and an approval in their name on this box's live database.

The verdict runs the chain production runs, in a transaction it rolls back, and sends nothing: the order parser, the
recorded authorization, the post check in the active preset, one consent per person, and the identity an approval
acts as. RED means an admin with a Slack and a GitLab login is refused; an admin without a GitLab login, or no admin
at all, is a WARN.
"""

from pkgutil import resolve_name

from django.db import transaction

from teatree.box_probe.box_probe_rows import State
from teatree.core.answering.on_behalf_order import authorize_on_behalf, consenting_people
from teatree.core.modelkit.merge_order import Act, on_behalf_order
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
from teatree.core.models.operator_identity import OperatorIdentity

_PROBE_REPO = "example/on-behalf-probe"
_PROBE_MR = f"https://gitlab.com/{_PROBE_REPO}/-/merge_requests/1"
_PROBE_SOURCE = "slack:on-behalf-probe:0.000000"


def _admins() -> list[OperatorIdentity]:
    return list(OperatorIdentity.objects.active().admins().filter(platform="slack").select_related("user"))


def _refusal(admin: OperatorIdentity) -> str:
    """The first step of the chain that refuses for *admin*, or ``""`` when every step passes."""
    order = on_behalf_order(f"post the findings and approve {_PROBE_MR} on my behalf")
    if order is None or {Act.POST, Act.APPROVE} - order.acts:
        return "the order parser reads no post and approve in an order that names both"
    review = on_behalf_order("Skimming is not enough. Please do a thorough review")
    if review is None or {Act.POST, Act.APPROVE} - review.acts:
        return "an admin's request for a review is not read as the order to post its findings and approve"
    gitlab = admin.on("gitlab")
    if gitlab is None:
        return ""
    authorize_on_behalf(_PROBE_MR, [Act.POST, Act.APPROVE], admin.handle, source=_PROBE_SOURCE)
    authorize_on_behalf(_PROBE_MR, [Act.APPROVE], gitlab.key, source=_PROBE_SOURCE)
    resolve_live_authorization = resolve_name("teatree.cli.review.authorize.resolve_live_authorization")
    if refusal := resolve_live_authorization(scope=f"{_PROBE_REPO}!1", action="post_comment").refusal:
        return f"the post check refuses a recorded order: {refusal.splitlines()[0]}"
    if consenting_people(canonical_on_behalf_target(f"{_PROBE_REPO}!1", forge="gitlab"), Act.APPROVE) != [gitlab.key]:
        return f"two spellings of {gitlab.key}'s consent read as more than one person"
    return ""


def on_behalf_verdict() -> tuple[State, str]:
    """RED only when an admin with a Slack and a GitLab login is refused; an admin without a GitLab login is a WARN."""
    admins = _admins()
    set_up = [admin for admin in admins if admin.on("gitlab") is not None]
    if not set_up:
        return State.WARN, "not set up on this box: no admin with a Slack and a GitLab login"
    with transaction.atomic():
        refusals = [why for admin in set_up if (why := _refusal(admin))]
        transaction.set_rollback(True)
    if refusals:
        return State.RED, "; ".join(refusals)
    passed = f"order, post check and approve identity pass for {len(set_up)} admin(s)"
    if missing := [admin.key for admin in admins if admin not in set_up]:
        return State.WARN, f"{passed}; no GitLab login for {', '.join(missing)}"
    return State.OK, passed
