from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from django.apps import AppConfig

from teatree.core import overlay_loader
from teatree.core.process_freshness import record_loaded_snapshot

if TYPE_CHECKING:
    from pathlib import Path

    from teatree.core.managers_task_claim import ClaimCandidate


def _agent_sandbox_seat_gate() -> Callable[["ClaimCandidate"], str]:
    for overlay in overlay_loader.get_all_overlays().values():
        if (sandbox := overlay.agent_sandbox) is not None:
            return cast("Callable[[ClaimCandidate], str]", sandbox.seat_gate())
    return lambda _task: ""


def _quarantine_alarm(record: "Path", added: int) -> None:
    from teatree.core.factory.git_quarantine_alarm import raise_quarantine_alarm

    raise_quarantine_alarm(record, added)


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "teatree.core"
    verbose_name = "TeaTree Core"

    def ready(self) -> None:  # noqa: PLR6301 — Django AppConfig.ready() hook; on the class by Django contract, uses no self
        from teatree.core.admission.runtime_hooks import hooks
        from teatree.core.admission_hooks import (
            admission_unmeasured,
            overlay_run_places,
            read_quota_signal,
            token_brakes_apply,
        )
        from teatree.core.agent_admission import pending_lane_denial
        from teatree.core.forge_push_verdict import gate_hooks_judgement
        from teatree.core.managers_task_claim import SeatGate, register_fleet_admission_refusal, register_task_admission
        from teatree.core.model_registries import populate_model_registries
        from teatree.core.signals import register_signals
        from teatree.loops.enable_verdict import fleet_admission_refusal
        from teatree.utils.git_containment.drift import Quarantine
        from teatree.utils.git_containment.gated_write import SlotJudge

        hooks.quota_signal = read_quota_signal
        hooks.capacity = overlay_run_places
        hooks.token_brakes = token_brakes_apply
        hooks.unmeasured = admission_unmeasured
        populate_model_registries()
        register_signals()
        register_fleet_admission_refusal(fleet_admission_refusal)
        register_task_admission(pending_lane_denial)
        SeatGate.factory = _agent_sandbox_seat_gate
        SlotJudge.judge = gate_hooks_judgement
        Quarantine.alarm = _quarantine_alarm
        # Freeze the migration heads this interpreter loaded, BEFORE any DB access.
        # It is the only moment the answer is knowable: from here on the files on disk can be
        # fast-forwarded under a running process while its imported model classes stay old.
        record_loaded_snapshot()
