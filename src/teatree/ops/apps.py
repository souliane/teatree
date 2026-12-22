from collections.abc import Callable
from pkgutil import resolve_name
from typing import Any, override

from django.apps import AppConfig

from teatree.box_probe.write_window_guard import install as install_write_window_guard
from teatree.secret_store.secret_manager import accounts_for_pool, has_model_enrollment, is_instance_model_entry
from teatree.utils.git_read_login import register_read_login
from teatree.utils.secrets import register_account_authority, register_account_source


def _on_first_call(dotted: str) -> Callable[..., Any]:
    """The function at *dotted*, imported when first called, so registering it costs the boot nothing."""

    def call(*args: object, **kwargs: object) -> object:
        return resolve_name(dotted)(*args, **kwargs)

    return call


class OpsAppConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "teatree.ops"

    @override
    def ready(self) -> None:
        from teatree.core.modelkit import event_handler_declarations
        from teatree.core.modelkit.gate_registry import (
            CARD_CONVERSATION,
            CARD_OPTION_READING,
            CONSENTED_APPROVE,
            FACTORY_MERGED,
            GITHUB_OPERATOR_APPROVE,
            INVESTIGATE_PARK,
            OPEN_OBLIGATION,
            ORPHAN_DATABASES,
            RAISE_OPEN_ITEM,
            SHIP_CHANGE_CHECKS,
            STALL_ROUTE,
            START_CARD_PRIORITY,
            UNPARK_TICKET,
            register_resolver,
        )
        from teatree.loops.worker_beats import register_worker_beat
        from teatree.ops.models.owner_ask_vocabulary import DELIVERY_READBACK

        register_resolver(START_CARD_PRIORITY, _on_first_call("teatree.started_tickets.intake.start_card_priority"))
        register_resolver(STALL_ROUTE, _on_first_call("teatree.agents.stall_route.alternative"))
        register_resolver(INVESTIGATE_PARK, _on_first_call("teatree.started_tickets.ladder.investigate_park"))
        register_resolver(UNPARK_TICKET, _on_first_call("teatree.started_tickets.parks.unpark"))
        register_resolver(CONSENTED_APPROVE, _on_first_call("teatree.approvals.owner_reviewer.approve_as_consented"))
        register_resolver(
            GITHUB_OPERATOR_APPROVE,
            _on_first_call("teatree.approvals.github_operator_approval.publish_github_approval"),
        )
        register_resolver(
            SHIP_CHANGE_CHECKS, _on_first_call("teatree.core.management.commands._ship.checks.change_refusal")
        )
        register_resolver(RAISE_OPEN_ITEM, _on_first_call("teatree.owner_asks.obligations.raise_open_item"))
        register_resolver(OPEN_OBLIGATION, _on_first_call("teatree.owner_asks.obligations.is_open_obligation"))
        register_resolver(DELIVERY_READBACK, _on_first_call("teatree.owner_asks.delivery.refusal"))
        register_resolver(ORPHAN_DATABASES, _on_first_call("teatree.ticket_database.database_reclaim.orphan_databases"))
        register_resolver(FACTORY_MERGED, _on_first_call("teatree.ops.models.ForgeWrite.objects.merge_sent"))
        register_resolver(CARD_OPTION_READING, _on_first_call("teatree.owner_asks.option_reading.picked_option"))
        register_resolver(
            CARD_CONVERSATION, _on_first_call("teatree.ticket_intake.intake_refine_dispatch.open_card_conversation")
        )
        register_worker_beat("owner-ask-snapshot", _on_first_call("teatree.owner_asks.snapshot.republish_when_old"))
        register_read_login(_on_first_call("teatree.forge_identity.readers.read_login"))
        register_account_source(accounts_for_pool)
        register_account_authority(has_model_enrollment, is_instance_model_entry)
        event_handler_declarations.declare("teatree.source_activity.job_reactions.JOB_SUCCEEDED")
        install_write_window_guard()
