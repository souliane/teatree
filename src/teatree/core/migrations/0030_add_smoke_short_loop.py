import datetime

from django.db import migrations

LOOP = "smoke_short"
ROW = {
    "prompt": None,
    "script": "src/teatree/loops/smoke_short/loop.py",
    "run_in_sub_agent": True,
    "description": "Runs the short smoke tier at 01:00: scripted steps with no person and no merge, rolled back so "
    "they keep no row; a failed step files one fix ticket that says it ran on a schedule.",
    "overlay": "",
    "delay_seconds": 86400,
    "daily_at": datetime.time(1, 0),
    "enabled": None,
    "colleague_facing": False,
}


def forwards(apps, schema_editor) -> None:
    alias = schema_editor.connection.alias
    apps.get_model("core", "Loop").objects.using(alias).get_or_create(name=LOOP, defaults=ROW)
    for mode in apps.get_model("core", "Mode").objects.using(alias).all():
        if isinstance(mode.entries, dict) and LOOP not in mode.entries:
            mode.entries = {**mode.entries, LOOP: False}
            mode.save(using=alias, update_fields=["entries"])


class Migration(migrations.Migration):
    dependencies = [("core", "0029_remove_factoryfigures_control_storage")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
