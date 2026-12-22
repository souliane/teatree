from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def _change_waits(apps: Apps, schema_editor: BaseDatabaseSchemaEditor, current: str, replacement: str) -> None:
    known_issue = apps.get_model("core", "KnownIssue")
    known_issue.objects.using(schema_editor.connection.alias).filter(
        kind="access_refused",
        severity=current,
        summary__startswith="The model provider refused a run (",
        summary__contains=". Effect: the work on that lane waits and starts again at ",
    ).update(severity=replacement)


def downgrade_waits(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    _change_waits(apps, schema_editor, "critical", "info")


def restore_wait_severity(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    _change_waits(apps, schema_editor, "info", "critical")


class Migration(migrations.Migration):
    dependencies = [("core", "0014_finding_severity")]

    operations = [migrations.RunPython(downgrade_waits, restore_wait_severity)]
