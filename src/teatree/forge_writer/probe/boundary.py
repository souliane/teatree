"""Every row that asks whether the forge writer's boundary holds, in the order a reader wants them."""

from teatree.box_probe.box_probe_rows import Row, State
from teatree.forge_writer.probe.push_reach import PUSH_REACH_CHECK, push_reach_row
from teatree.forge_writer.probe.rows import bot_membership_row, health_row, metadata_row, owner_pool_row
from teatree.forge_writer.probe.secret_manager import secret_manager_row
from teatree.forge_writer.probe.writer_rules import WRITER_RULES_CHECKS, writer_rules_rows
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.seam_default.credentials import factory_bot_token


def forge_writer_rows() -> list[Row]:
    relay = ForgeWriterRelay.for_venue()
    writer, health = health_row(relay)
    if relay is None:
        return [writer]
    bot_token = factory_bot_token()
    return [
        writer,
        metadata_row(),
        secret_manager_row(),
        bot_membership_row(health, bot_token=bot_token),
        owner_pool_row(health),
        *writer_rules_rows(bot_token=bot_token),
    ]


def measurement_rows() -> list[Row]:
    answered = {row.check: row for row in (*forge_writer_rows(), push_reach_row())}
    return [
        answered.get(check) or Row(check, State.WARN, "no answer: the writer is not reachable")
        for check in (*WRITER_RULES_CHECKS, PUSH_REACH_CHECK)
    ]
