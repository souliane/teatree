from django.db import migrations

STAGE_SETTING = "agent_stage_models"
FIELD_OF = {"agent_phase_models": "model", "agent_phase_harness": "harness"}


def forwards(apps, schema_editor) -> None:
    settings = apps.get_model("core", "ConfigSetting").objects.using(schema_editor.connection.alias)
    old_rows = settings.filter(key__in=FIELD_OF).only("scope", "key", "value")
    stages: dict[str, dict[str, dict[str, object]]] = {}
    for row in old_rows:
        if isinstance(row.value, dict):
            for phase, choice in row.value.items():
                stages.setdefault(row.scope, {}).setdefault(str(phase), {})[FIELD_OF[row.key]] = choice
    for scope, value in stages.items():
        settings.update_or_create(scope=scope, key=STAGE_SETTING, defaults={"value": value})
    old_rows.delete()


def backwards(apps, schema_editor) -> None:
    settings = apps.get_model("core", "ConfigSetting").objects.using(schema_editor.connection.alias)
    stage_rows = settings.filter(key=STAGE_SETTING).only("scope", "value")
    for row in stage_rows:
        for key, field in FIELD_OF.items():
            value = {
                phase: choice[field]
                for phase, choice in (row.value if isinstance(row.value, dict) else {}).items()
                if isinstance(choice, dict) and field in choice
            }
            if value:
                settings.update_or_create(scope=row.scope, key=key, defaults={"value": value})
    stage_rows.delete()


class Migration(migrations.Migration):
    dependencies = [("core", "0036_ownerintervention")]

    operations = [migrations.RunPython(forwards, backwards)]
