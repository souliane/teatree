# The recorded source of a self-repair start approval names the factory's own repair as it now reads.

from django.db import migrations

_BEFORE = "self repair: the factory filed this ticket for a real fault it found itself, one repair at a time"
_AFTER = "self repair: the factory's own repair of a fault it or its loops found, started with no start card"


def _restamp(apps, old: str, new: str) -> None:
    ticket = apps.get_model("core", "Ticket")
    for row in ticket.objects.filter(extra__start_approval__source=old).only("extra"):
        row.extra["start_approval"]["source"] = new
        row.save(update_fields=["extra"])


def forwards(apps, schema_editor) -> None:
    _restamp(apps, _BEFORE, _AFTER)


def backwards(apps, schema_editor) -> None:
    _restamp(apps, _AFTER, _BEFORE)


class Migration(migrations.Migration):
    dependencies = [("core", "0004_text_check_fix_kind")]

    operations = [migrations.RunPython(forwards, backwards)]
