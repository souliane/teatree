"""The consent a colleague approval names when the factory approves a colleague's merge request as the owner.

The owner's standing grant for colleague approvals, or a one-shot consent for exactly this merge request (spent in the
same transaction as the approval). Outside the factory's own repositories, or on a person's factory merge request, the
standing design is named when neither is recorded.
"""

from collections.abc import Callable
from dataclasses import dataclass

from django.db import transaction

from teatree.config.repos_row import RepoAction, allows
from teatree.core.models import OnBehalfApproval, OwnerGrant, OwnerGrantUse
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
from teatree.core.models.on_behalf_consent import Consent
from teatree.core.models.operator_identity import canonical_operator_key
from teatree.hooks.gate_escape import COLLEAGUE_APPROVE_GATE

APPROVE = "approve"
ACTOR = "factory owner reviewer"
STANDING_DESIGN = "standing design: the factory approves a colleague's merge request as the owner"
FACTORY_STANDING_DESIGN = "standing design: the factory approves a person's factory merge request as the owner"
RENOVATE_STANDING_DESIGN = "standing design: the factory approves a reviewed Renovate merge request as the owner"


class ConsentMissingError(PermissionError):
    pass


class ApprovalNotPostedError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ColleagueApproval:
    slug: str
    iid: int
    owner: str
    human_factory: bool = False
    url: str = ""

    @property
    def target(self) -> str:
        return canonical_on_behalf_target(f"{self.slug}!{self.iid}")

    @property
    def under_standing_design(self) -> bool:
        return self.human_factory or not allows(self.slug, RepoAction.WRITE_AS_BOT, forge="gitlab")

    def standing_grant(self) -> OwnerGrant | None:
        """The owner's standing grant for colleague approvals that covers this merge request, if they recorded one."""
        return OwnerGrant.objects.covering(COLLEAGUE_APPROVE_GATE, [self.target, self.slug])

    def run(self, post: Callable[[str], tuple[str, int]]) -> str:
        """Post the approval naming the consent to *post*; ``""`` once posted, else why the post did not land."""
        grant = self.standing_grant()
        if grant is not None:
            message, exit_code = post(f"owner grant {grant.pk}")
            if exit_code != 0:
                return message
            OwnerGrantUse.objects.pass_gate(COLLEAGUE_APPROVE_GATE, actor=ACTOR, subjects=[self.target])
            return ""
        try:
            with transaction.atomic():
                consent = self._spend_one_shot()
                _posted_or_raise(post, f"one-shot consent {consent.pk}")
        except ConsentMissingError as missing:
            if not self.under_standing_design:
                return str(missing)
            message, exit_code = post(FACTORY_STANDING_DESIGN if self.human_factory else STANDING_DESIGN)
            return message if exit_code != 0 else ""
        except ApprovalNotPostedError as not_posted:
            return str(not_posted)
        return ""

    def _spend_one_shot(self) -> OnBehalfApproval:
        row = Consent.spend(canonical_operator_key(f"gitlab:{self.owner}"), self.url or self.target, APPROVE)
        if row is None:
            msg = (
                f"no recorded owner consent covers approving {self.target} as {self.owner}: there is no standing "
                f"owner grant for colleague approvals and no one-shot consent from {self.owner} for this merge request"
            )
            raise ConsentMissingError(msg)
        return row


def _posted_or_raise(post: Callable[[str], tuple[str, int]], consent: str) -> None:
    """Raising rolls the spent consent back: a one-shot consent is used only by an approval that was posted."""
    message, exit_code = post(consent)
    if exit_code != 0:
        raise ApprovalNotPostedError(message)
