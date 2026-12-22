from teatree.core.merge.second_opinion_gate import registered_overlays
from teatree.utils.pr_ref import PrRef


def assert_merge_approved(ref: PrRef, head: str) -> None:
    approval = next(filter(None, (overlay.merge_approval for overlay in registered_overlays())), None)
    if approval is not None:
        approval.assert_approved(ref, head)
