from django.db import migrations, models
from django.utils import timezone


def repair_reversed_attempts(apps, schema_editor) -> None:
    attempts = apps.get_model("core", "TaskAttempt").objects.using(schema_editor.connection.alias)
    attempts.filter(started_at__gt=models.F("ended_at")).update(started_at=models.F("ended_at"))


class Migration(migrations.Migration):
    dependencies = [("core", "0008_ticket_sweep_run_task")]
    operations = [
        migrations.AlterField(
            model_name="taskattempt",
            name="started_at",
            field=models.DateTimeField(blank=True, default=timezone.now, editable=False),
        ),
        # Install the trigger before the repair so a finishing worker cannot insert a reversed row between them.
        migrations.RunSQL(
            sql="""
                CREATE FUNCTION teatree_order_attempt_times() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    NEW.started_at := NEW.ended_at;
                    RETURN NEW;
                END;
                $$;
                CREATE TRIGGER teatree_order_attempt_times BEFORE INSERT OR UPDATE OF started_at, ended_at
                    ON teatree_taskattempt FOR EACH ROW WHEN (NEW.started_at > NEW.ended_at)
                    EXECUTE FUNCTION teatree_order_attempt_times();
            """,
            reverse_sql="""
                DROP TRIGGER teatree_order_attempt_times ON teatree_taskattempt;
                DROP FUNCTION teatree_order_attempt_times();
            """,
        ),
        migrations.RunPython(repair_reversed_attempts, migrations.RunPython.noop),
    ]
