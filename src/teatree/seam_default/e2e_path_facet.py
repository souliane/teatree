"""The review hooks the instance answers from its changed paths alone: e2e need, display impact, specs, visual QA."""

from typing import override

from teatree.core.evidence.e2e_need import E2eNeed
from teatree.merge_gates import e2e_need_paths
from teatree.seam_default.merge_request_facet import MergeRequestHooks


class E2ePathHooks(MergeRequestHooks):
    """Each answer derives from the one set of path rules in :mod:`teatree.merge_gates.e2e_need_paths`."""

    @override
    def classify_e2e_need(self, changed_files: list[str]) -> E2eNeed:
        return e2e_need_paths.classify_e2e_need(changed_files)

    @override
    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        """An unsure change is impacting until a recorded assessment says otherwise."""
        return self.classify_e2e_need(changed_files) is not E2eNeed.NO

    @override
    @staticmethod
    def e2e_specs_to_run(changed_files: list[str]) -> tuple[str, ...]:
        return e2e_need_paths.e2e_specs_to_run(changed_files)

    @override
    @staticmethod
    def visual_qa_targets(changed_files: list[str]) -> list[str]:
        return ["/"] if e2e_need_paths.frontend_source_changed(changed_files) else []

    @staticmethod
    def changes_runtime_frontend(changed_files: list[str]) -> bool:
        return e2e_need_paths.frontend_source_changed(changed_files)
