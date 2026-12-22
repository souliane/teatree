from django.db import migrations

LOOP = "devops_thread"
ACTION = "devops_thread_refresh"


def forwards(apps, schema_editor) -> None:
    alias = schema_editor.connection.alias
    apps.get_model("core", "Loop").objects.using(alias).filter(name=LOOP).delete()
    apps.get_model("core", "LoopState").objects.using(alias).filter(name=LOOP).delete()
    for mode in apps.get_model("core", "Mode").objects.using(alias).all():
        changed = []
        if isinstance(mode.entries, dict) and LOOP in mode.entries:
            mode.entries = {name: on for name, on in mode.entries.items() if name != LOOP}
            changed.append("entries")
        if isinstance(mode.allowed_actions, list) and ACTION in mode.allowed_actions:
            mode.allowed_actions = [name for name in mode.allowed_actions if name != ACTION]
            changed.append("allowed_actions")
        if changed:
            mode.save(using=alias, update_fields=changed)


class Migration(migrations.Migration):
    dependencies = [("core", "0014_bot_ping_refused")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
