from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

_CHOICES = [("critical", "Critical"), ("error", "Error"), ("warning", "Warning"), ("info", "Info")]


def use_warning(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    firing = apps.get_model("core", "SelfImproveFiring")
    firing.objects.using(schema_editor.connection.alias).filter(severity="warn").update(severity="warning")


def restore_warn(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    firing = apps.get_model("core", "SelfImproveFiring")
    firing.objects.using(schema_editor.connection.alias).filter(severity="warning").update(severity="warn")


class Migration(migrations.Migration):
    dependencies = [("core", "0013_review_assignment_mention_dispatch")]

    operations = [
        migrations.AlterField(
            model_name="knownissue",
            name="severity",
            field=models.CharField(choices=_CHOICES, default="warning", max_length=16),
        ),
        migrations.AlterField(
            model_name="selfimprovefiring",
            name="severity",
            field=models.CharField(choices=_CHOICES, max_length=16),
        ),
        migrations.RunPython(use_warning, restore_warn),
    ]
