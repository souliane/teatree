from datetime import UTC, datetime

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

_LEGACY_WAIT_KEY = "recorded_wait"


def copy_saved_wait_deadlines(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    ticket_model = apps.get_model("core", "Ticket")
    tickets = ticket_model.objects.using(schema_editor.connection.alias)
    for ticket in tickets.filter(extra__has_key=_LEGACY_WAIT_KEY).only("extra").iterator():
        wait = ticket.extra.get(_LEGACY_WAIT_KEY) if isinstance(ticket.extra, dict) else None
        if not isinstance(wait, dict):
            continue
        reason = wait.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            continue
        try:
            until = datetime.fromisoformat(str(wait.get("until", "")))
            deadline = until.astimezone(UTC) if until.utcoffset() is not None else None
        except (OverflowError, ValueError):
            continue
        if deadline is not None:
            tickets.filter(pk=ticket.pk).update(recorded_wait_deadline=deadline)


class Migration(migrations.Migration):
    dependencies = [("core", "0014_bot_ping_refused")]

    operations = [
        migrations.AddField(
            model_name="ticket",
            name="recorded_wait_deadline",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(copy_saved_wait_deadlines, migrations.RunPython.noop),
    ]
