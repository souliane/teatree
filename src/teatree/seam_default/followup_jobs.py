from teatree.approvals.owner_reviewer import OwnerReviewerScanner
from teatree.colleague_review.review_rerequest import ReviewReRequestScanner
from teatree.config import get_effective_settings
from teatree.core.backend_factory import OverlayBackends
from teatree.core.forge_host_factory import host_serving
from teatree.loop.scanners.base import Scanner
from teatree.merge_critic.critic_first_run import CriticFirstRunDigestScanner
from teatree.merge_gates.own_mr_merge import OwnMrMergeScanner
from teatree.owner_asks.coordinator_watch import CoordinatorWatchScanner
from teatree.owner_asks.planning_questions import PlanningAnswerScanner
from teatree.owner_asks.scanner import OwnerAskLoopScanner
from teatree.scorecard.scanner import ScorecardScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import declared_repos
from teatree.smoke.smoke_followup import SmokeFollowUpScanner


def factory_followup_scanners(backend: OverlayBackends) -> list[Scanner]:
    if backend.name != FACTORY_OVERLAY:
        return []
    recording: list[Scanner] = [
        PlanningAnswerScanner(),
        CoordinatorWatchScanner(overlay_name=backend.name),
        OwnerAskLoopScanner(),
    ]
    hosts, overlay = backend.hosts, backend.overlay
    if not hosts or backend.messaging is None or overlay is None or overlay.loop_merge_guard is None:
        return recording
    owner = tuple(get_effective_settings(backend.name).user_identity_aliases)
    factory_host = host_serving(declared_repos().factory_project, hosts)
    return [
        *recording,
        ReviewReRequestScanner(messaging=backend.messaging, hosts=hosts, identities=owner, overlay_name=backend.name),
        OwnMrMergeScanner(
            hosts=hosts, owner_identities=owner, overlay_name=backend.name, merge_guard=overlay.loop_merge_guard
        ),
        OwnerReviewerScanner(hosts=hosts, owner_identities=owner, overlay_name=backend.name),
        CriticFirstRunDigestScanner(overlay_name=backend.name),
        ScorecardScanner(overlay_name=backend.name, ours=owner),
        *([SmokeFollowUpScanner(host=factory_host, overlay_name=backend.name)] if factory_host else []),
    ]
