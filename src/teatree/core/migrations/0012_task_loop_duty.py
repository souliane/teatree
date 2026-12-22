from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def identify_sweep_amendments(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    tasks = apps.get_model("core", "Task").objects.using(alias)
    jobs = apps.get_model("django_tasks_database", "DBTaskResult").objects.using(alias)
    amendments = tasks.filter(
        phase="planning", status__in=("pending", "claimed"), execution_reason__startswith="rubric-amendment:"
    )
    amendments.update(loop_duty="ship")
    for pk in amendments.filter(status="pending").values_list("pk", flat=True).iterator():
        jobs.filter(task_path="teatree.core.tasks.execute_task", status="READY", args_kwargs__args__0=pk).update(
            queue_name="periodic"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0011_attempt_outcome_recorded_at"),
        ("django_tasks_database", "0021_conditional_partial_index_ordering"),
    ]
    operations = [
        migrations.AddField(
            model_name="task",
            name="loop_duty",
            field=models.CharField(blank=True, db_default="", default="", max_length=64),
        ),
        migrations.RunPython(identify_sweep_amendments, migrations.RunPython.noop),
    ]
