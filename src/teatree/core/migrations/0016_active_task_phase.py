from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.models.functions import RowNumber

_PHASE_KEY = models.Case(
    models.When(phase__in=("code", "coding"), then=models.Value("coding")),
    models.When(phase__in=("e2e-review", "e2e_review", "e2e_reviewing"), then=models.Value("e2e_reviewing")),
    models.When(phase__in=("plan", "planning"), then=models.Value("planning")),
    models.When(
        phase__in=("request_review", "requesting_review", "request-review"), then=models.Value("requesting_review")
    ),
    models.When(phase__in=("retro", "retrospect", "retrospecting"), then=models.Value("retro")),
    models.When(phase__in=("review", "reviewing"), then=models.Value("reviewing")),
    models.When(phase__in=("scope", "scoping"), then=models.Value("scoping")),
    models.When(phase__in=("ship", "shipping"), then=models.Value("shipping")),
    models.When(phase__in=("test", "testing"), then=models.Value("testing")),
    default=models.F("phase"),
)
_ACTIVE_SLOT = models.Q(owns_phase_slot=True, parent_task__isnull=True, status__in=["claimed", "pending"]) & ~models.Q(
    phase=""
)
_DEFINE_IDENTITY = """
    CREATE FUNCTION teatree_task_has_phase_identity(candidate teatree_task) RETURNS boolean
        LANGUAGE sql STABLE AS $$
        SELECT candidate.parent_task_id IS NOT NULL
            OR EXISTS (
                SELECT FROM teatree_ticket AS ticket WHERE ticket.id = candidate.ticket_id
                AND starts_with(ticket.issue_url, 'https://t3.invalid/factory/loop/issues/1#slack=standing/')
            )
            OR (candidate.phase IN ('code', 'coding') AND EXISTS (
                SELECT FROM teatree_task_part AS part
                WHERE part.task_id = candidate.id AND part.ticket_id = candidate.ticket_id
            ))
            OR (candidate.phase IN ('review', 'reviewing') AND EXISTS (
                SELECT FROM teatree_auto_review_dispatch AS review
                WHERE review.task_id = candidate.id AND review.head_sha <> ''
            ))
            OR (candidate.phase = 'critic_reviewing' AND EXISTS (
                SELECT FROM teatree_critic_dispatch AS critic
                WHERE critic.task_id = candidate.id AND critic.ticket_id = candidate.ticket_id
            ))
            OR (candidate.phase IN ('answering', 'coordinating') AND (
                EXISTS (
                    SELECT FROM teatree_session_command AS command
                    WHERE command.task_id = candidate.id AND command.ticket_id = candidate.ticket_id
                        AND command.outcome = 'queued_followup'
                )
                OR (candidate.slack_origin->>'channel' <> '' AND candidate.slack_origin->>'slack_ts' <> '')
            ));
    $$;
"""
_CHECK_IDENTITY = """
    CREATE FUNCTION teatree_check_task_phase_identity() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF EXISTS (
            SELECT FROM teatree_task AS candidate WHERE candidate.id = NEW.id
                AND NOT candidate.owns_phase_slot AND candidate.parent_task_id IS NULL
                AND candidate.status IN ('claimed', 'pending') AND candidate.phase <> ''
                AND teatree_task_has_phase_identity(candidate) IS NOT TRUE
        ) THEN
            RAISE check_violation USING CONSTRAINT = 'task_phase_slot_identity',
                MESSAGE = 'task_phase_slot_identity requires independent work for an exempt active task';
        END IF;
        RETURN NULL;
    END;
    $$;
    CREATE CONSTRAINT TRIGGER task_phase_slot_identity
        AFTER INSERT OR UPDATE OF owns_phase_slot, parent_task_id, ticket_id, status, phase, slack_origin
        ON teatree_task DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN (NOT NEW.owns_phase_slot AND NEW.parent_task_id IS NULL AND NEW.status IN ('claimed', 'pending'))
        EXECUTE FUNCTION teatree_check_task_phase_identity();
"""


def reconcile_phase_slots(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    tasks = apps.get_model("core", "Task").objects.using(schema_editor.connection.alias)
    schema_editor.execute(
        "UPDATE teatree_task AS candidate SET owns_phase_slot = false WHERE teatree_task_has_phase_identity(candidate)"
    )
    claimed_first = models.Case(models.When(status="claimed", then=models.Value(0)), default=models.Value(1))
    duplicates = (
        tasks.filter(_ACTIVE_SLOT)
        .annotate(
            phase_rank=models.Window(
                expression=RowNumber(),
                partition_by=(models.F("ticket_id"), _PHASE_KEY),
                order_by=(claimed_first.asc(), models.F("pk").desc()),
            )
        )
        .filter(phase_rank__gt=1)
    )
    duplicate_rows = list(duplicates.values_list("pk", "status"))
    if any(status == "claimed" for _, status in duplicate_rows):
        msg = "Active phase migration needs duplicate claims to settle before it can enforce phase uniqueness"
        raise RuntimeError(msg)
    tasks.filter(pk__in=[pk for pk, _ in duplicate_rows]).update(
        status="failed",
        failure_kind="superseded",
        failure_reason="superseded: another active task owns this ticket phase",
    )


class Migration(migrations.Migration):
    dependencies = [("core", "0015_ticket_wait_deadline")]

    operations = [
        migrations.AddField(
            model_name="task",
            name="owns_phase_slot",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.RunSQL(_DEFINE_IDENTITY, "DROP FUNCTION teatree_task_has_phase_identity(teatree_task)"),
        migrations.RunPython(reconcile_phase_slots, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.UniqueConstraint(
                "ticket", _PHASE_KEY, condition=_ACTIVE_SLOT, name="task_active_phase_unique"
            ),
        ),
        migrations.RunSQL(
            _CHECK_IDENTITY,
            "DROP TRIGGER task_phase_slot_identity ON teatree_task; DROP FUNCTION teatree_check_task_phase_identity()",
        ),
    ]
