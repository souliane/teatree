# The start of ops' migrations for a new PostgreSQL control database, made from the current models. Its last
# operation installs the owner-ask store's database guards: an ask moves forward only with evidence, and the owner's
# words never change. Each guard is a PL/pgSQL function and a row trigger; a trigger's WHEN may not hold a subquery,
# so a test that needs one lives in ``violation``, inside the function.

from dataclasses import dataclass

import django.db.models.deletion
import django.db.models.functions.text
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

_EVENT_FOR_THE_STEP = (
    "SELECT 1 FROM ops_owneraskevent AS event WHERE event.ask_id = OLD.id AND event.kind = 'transition' "
    "AND event.from_state = OLD.state AND event.to_state = NEW.state"
)
_OWNER_ASK = "SELECT 1 FROM ops_ownerask AS ask WHERE ask.id = NEW.ask_id AND ask.origin = 'owner'"
_VERSION_NOT_IN_HIS_WORDS = "NEW.status = 'in_force' AND NEW.author <> 'owner' AND NEW.accepted_proof_ref = ''"


@dataclass(frozen=True)
class _Guard:
    name: str
    table: str
    event: str
    when: str
    violation: str
    message: str

    def statements(self) -> list[str]:
        condition = f"WHEN ({self.when}) " if self.when else ""
        function = (
            f"CREATE OR REPLACE FUNCTION {self.name}() RETURNS trigger LANGUAGE plpgsql AS $guard$ BEGIN "
            f"IF {self.violation or 'TRUE'} THEN RAISE EXCEPTION '{self.message}' "
            "USING ERRCODE = 'integrity_constraint_violation'; END IF; RETURN NEW; END; $guard$"
        )
        trigger = (
            f"CREATE TRIGGER {self.name} BEFORE {self.event} ON {self.table} FOR EACH ROW "
            f"{condition}EXECUTE FUNCTION {self.name}()"
        )
        return [function, trigger]

    def reversal(self) -> list[str]:
        return [f"DROP TRIGGER IF EXISTS {self.name} ON {self.table}", f"DROP FUNCTION IF EXISTS {self.name}()"]


GUARDS = (
    _Guard(
        "ops_ownerask_is_born_asked",
        "ops_ownerask",
        "INSERT",
        "NEW.state <> 'asked'",
        "",
        "owner ask: an ask is born asked",
    ),
    _Guard(
        "ops_ownerask_moves_forward_with_evidence",
        "ops_ownerask",
        "UPDATE OF state",
        "NEW.state <> OLD.state",
        f"NOT EXISTS ({_EVENT_FOR_THE_STEP})",
        "owner ask: a state moves one step forward, with its evidence event",
    ),
    _Guard(
        "ops_ownerask_origin_never_changes",
        "ops_ownerask",
        "UPDATE OF origin",
        "NEW.origin <> OLD.origin",
        "",
        "owner ask: who raised an ask never changes",
    ),
    _Guard(
        "ops_owneraskevent_is_never_rewritten",
        "ops_owneraskevent",
        "UPDATE",
        "",
        "",
        "owner ask event: a recorded event is never rewritten",
    ),
    _Guard(
        "ops_owneraskevent_only_the_owner_closes_his_ask",
        "ops_owneraskevent",
        "INSERT",
        "NEW.kind = 'transition' AND NEW.to_state IN ('acknowledged', 'withdrawn') AND NEW.actor <> 'owner'",
        f"EXISTS ({_OWNER_ASK})",
        "owner ask: only the owner closes an ask they raised",
    ),
    _Guard(
        "ops_owneraskversion_owner_ask_original_is_his",
        "ops_owneraskversion",
        "INSERT",
        _VERSION_NOT_IN_HIS_WORDS,
        f"EXISTS ({_OWNER_ASK})",
        "owner ask version: the owner''s ask is in force in their words",
    ),
    _Guard(
        "ops_owneraskversion_owner_ask_stays_his",
        "ops_owneraskversion",
        "UPDATE",
        _VERSION_NOT_IN_HIS_WORDS,
        f"EXISTS ({_OWNER_ASK})",
        "owner ask version: the owner''s ask is in force in their words",
    ),
    _Guard(
        "ops_owneraskversion_words_never_change",
        "ops_owneraskversion",
        "UPDATE OF text, text_sha256",
        "NEW.text <> OLD.text OR NEW.text_sha256 <> OLD.text_sha256",
        "",
        "owner ask version: its words and their digest never change",
    ),
    _Guard(
        "ops_owneraskmessage_digest_never_changes",
        "ops_owneraskmessage",
        "UPDATE OF text_sha256",
        "NEW.text_sha256 <> OLD.text_sha256",
        "",
        "owner ask message: the digest of the owner''s words never changes",
    ),
)


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("core", "0001_postgres_start"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="GitLabProject",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("project_id", models.PositiveBigIntegerField(unique=True)),
                ("path", models.CharField(max_length=255, unique=True)),
            ],
        ),
        migrations.CreateModel(
            name="IntakeHoldEpisode",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(max_length=64, unique=True)),
                ("since", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="ScannerFaultOutage",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("scanner", models.CharField(max_length=255, unique=True)),
            ],
        ),
        migrations.CreateModel(
            name="UnreadableBroadcastLink",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("url", models.CharField(max_length=500, unique=True)),
                ("repository", models.CharField(max_length=255)),
                ("http_status", models.PositiveSmallIntegerField()),
                ("first_seen_at", models.DateTimeField(auto_now_add=True)),
                ("checked_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="AgentRunProvenance",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("run_token", models.CharField(max_length=32)),
                ("recorded_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("brief", models.JSONField(default=list)),
                ("canary_at", models.DateTimeField(blank=True, null=True)),
                (
                    "task",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="run_provenance", to="core.task"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="CapabilityFact",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("project_path", models.CharField(max_length=512)),
                ("action", models.CharField(max_length=16)),
                ("token_fingerprint", models.CharField(max_length=16)),
                ("capable", models.BooleanField()),
                ("access_level", models.PositiveSmallIntegerField(blank=True, null=True)),
                ("account", models.CharField(blank=True, default="", max_length=255)),
                ("reason", models.CharField(blank=True, default="", max_length=255)),
                ("measured_at", models.DateTimeField()),
                ("expires_at", models.DateTimeField(db_index=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("project_path", "action", "token_fingerprint"),
                        name="capability_fact_one_per_token_action",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="E2eLoginRefusal",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("entry", models.CharField(max_length=255)),
                ("customer", models.CharField(max_length=64)),
                ("account", models.CharField(max_length=255)),
                ("value_fingerprint", models.CharField(max_length=16)),
                ("refused_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("cleared_at", models.DateTimeField(blank=True, null=True)),
                ("cleared_why", models.CharField(blank=True, default="", max_length=255)),
                ("tickets", models.JSONField(default=list)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("cleared_at__isnull", True)),
                        fields=("entry", "customer"),
                        name="e2e_login_refusal_one_open_per_login",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="IntakeWaitingNote",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(max_length=64)),
                ("issue_url", models.URLField(max_length=512)),
                ("comment_id", models.PositiveBigIntegerField(default=0)),
                ("refused", models.CharField(blank=True, default="", max_length=512)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("overlay", "issue_url"), name="unique_intake_waiting_note")
                ],
            },
        ),
        migrations.CreateModel(
            name="Operator",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("gitlab_handle", models.CharField(max_length=255)),
                ("slack_id", models.CharField(default="", max_length=32)),
                (
                    "role",
                    models.CharField(
                        choices=[("admin", "Admin"), ("collaborator", "Collaborator")],
                        default="collaborator",
                        max_length=16,
                    ),
                ),
                (
                    "holds_merge_pool",
                    models.BooleanField(
                        default=False,
                        help_text="The one admin whose own token pool the forge writer holds; merges in an admin's name use it.",
                    ),
                ),
                ("role_changed_by", models.CharField(blank=True, default="", editable=False, max_length=255)),
                ("role_changed_at", models.DateTimeField(blank=True, editable=False, null=True)),
                ("role_changed_from", models.CharField(blank=True, default="", editable=False, max_length=255)),
                ("team", models.CharField(blank=True, default="", max_length=64)),
                (
                    "cap",
                    models.PositiveBigIntegerField(
                        blank=True,
                        help_text="Reserved for the per-operator ticket cap; nothing reads it yet.",
                        null=True,
                    ),
                ),
                ("active", models.BooleanField(default=True)),
                (
                    "user",
                    models.OneToOneField(
                        blank=True,
                        help_text="The user this person signs in as; `operators invite` sets it.",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="operator",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="OwnerAsk",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "origin",
                    models.CharField(
                        choices=[("owner", "Owner"), ("peer", "Peer"), ("scanner", "Scanner"), ("duty", "Duty")],
                        default="owner",
                        max_length=16,
                    ),
                ),
                ("requester", models.CharField(blank=True, default="", max_length=128)),
                ("origin_key", models.CharField(blank=True, default="", max_length=255)),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("slack_dm", "Slack Dm"),
                            ("mac_transcript", "Mac Transcript"),
                            ("import", "Import"),
                            ("cli", "Cli"),
                            ("obligation", "Obligation"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("asked", "Asked"),
                            ("planned", "Planned"),
                            ("in_flight", "In Flight"),
                            ("delivered", "Delivered"),
                            ("acknowledged", "Acknowledged"),
                            ("withdrawn", "Withdrawn"),
                        ],
                        default="asked",
                        max_length=16,
                    ),
                ),
                ("title", models.CharField(blank=True, default="", max_length=80)),
                ("agent_id", models.CharField(blank=True, default="", max_length=64)),
                ("generation", models.PositiveIntegerField(default=0)),
                ("last_evidence_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("flagged_at", models.DateTimeField(blank=True, null=True)),
                ("wait_until", models.DateTimeField(blank=True, null=True)),
                ("due_at", models.DateTimeField(blank=True, null=True)),
                ("condition", models.CharField(blank=True, db_default="", default="", max_length=32)),
                ("condition_args", models.JSONField(blank=True, db_default={}, default=dict)),
                ("role", models.CharField(blank=True, db_default="", default="", max_length=32)),
                ("why_summary", models.CharField(blank=True, db_default="", default="", max_length=280)),
                (
                    "asker",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="owner_asks",
                        to="ops.operator",
                    ),
                ),
                (
                    "task",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="owner_asks",
                        to="core.task",
                    ),
                ),
                (
                    "ticket",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="owner_asks",
                        to="core.ticket",
                    ),
                ),
            ],
            options={
                "ordering": ("pk",),
            },
        ),
        migrations.CreateModel(
            name="OwnerAskDispatch",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "step",
                    models.CharField(
                        choices=[
                            ("asked", "Asked"),
                            ("planned", "Planned"),
                            ("in_flight", "In Flight"),
                            ("delivered", "Delivered"),
                            ("acknowledged", "Acknowledged"),
                            ("withdrawn", "Withdrawn"),
                        ],
                        max_length=16,
                    ),
                ),
                ("generation", models.PositiveIntegerField()),
                (
                    "outcome",
                    models.CharField(
                        choices=[("running", "Running"), ("done", "Done"), ("worker_lost", "Worker Lost")],
                        default="running",
                        max_length=16,
                    ),
                ),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ask",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name="dispatches", to="ops.ownerask"
                    ),
                ),
                (
                    "task",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="owner_ask_dispatches",
                        to="core.task",
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "owner ask dispatches",
                "ordering": ("ask_id", "pk"),
            },
        ),
        migrations.CreateModel(
            name="OwnerAskEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("transition", "Transition"),
                            ("evidence", "Evidence"),
                            ("verify_mismatch", "Verify Mismatch"),
                            ("verify_cleared", "Verify Cleared"),
                            ("version_proposed", "Version Proposed"),
                            ("version_accepted", "Version Accepted"),
                            ("version_declined", "Version Declined"),
                            ("dispatched", "Dispatched"),
                            ("worker_lost", "Worker Lost"),
                            ("stale", "Stale"),
                            ("chased", "Chased"),
                            ("not_applied", "Not Applied"),
                            ("flagged", "Flagged"),
                            ("wait_accepted", "Wait Accepted"),
                            ("stalled", "Stalled"),
                            ("thread_unreadable", "Thread Unreadable"),
                            ("also_raised", "Also Raised"),
                            ("condition_read", "Condition Read"),
                        ],
                        max_length=24,
                    ),
                ),
                ("from_state", models.CharField(blank=True, default="", max_length=16)),
                ("to_state", models.CharField(blank=True, default="", max_length=16)),
                (
                    "ref_kind",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("forge_mr", "Forge Mr"),
                            ("file", "File"),
                            ("snippet", "Snippet"),
                            ("task", "Task"),
                            ("card", "Card"),
                            ("owner_message", "Owner Message"),
                            ("grant", "Grant"),
                            ("note", "Note"),
                            ("condition", "Condition"),
                        ],
                        default="",
                        max_length=16,
                    ),
                ),
                ("ref", models.CharField(blank=True, default="", max_length=1024)),
                ("observed", models.TextField(blank=True, default="")),
                (
                    "actor",
                    models.CharField(choices=[("owner", "Owner"), ("agent", "Agent"), ("loop", "Loop")], max_length=16),
                ),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ask",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name="events", to="ops.ownerask"
                    ),
                ),
            ],
            options={
                "ordering": ("ask_id", "pk"),
            },
        ),
        migrations.CreateModel(
            name="OwnerAskMessage",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("text_sha256", models.CharField(max_length=64)),
                ("shingle_digests", models.JSONField(blank=True, default=list)),
                ("source_ref", models.CharField(blank=True, default="", max_length=1024)),
                ("summary", models.CharField(blank=True, default="", max_length=240)),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("slack_dm", "Slack Dm"),
                            ("mac_transcript", "Mac Transcript"),
                            ("import", "Import"),
                            ("cli", "Cli"),
                            ("obligation", "Obligation"),
                        ],
                        max_length=16,
                    ),
                ),
                ("durable_key", models.CharField(max_length=255, unique=True)),
                ("captured_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("provenance", models.JSONField(blank=True, default=dict)),
                (
                    "disposition",
                    models.CharField(
                        choices=[
                            ("unfiled", "Unfiled"),
                            ("filed", "Filed"),
                            ("card_answer", "Card Answer"),
                            ("not_an_ask", "Not An Ask"),
                        ],
                        default="unfiled",
                        max_length=16,
                    ),
                ),
                ("disposition_reason", models.CharField(blank=True, default="", max_length=255)),
                (
                    "ask",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="messages",
                        to="ops.ownerask",
                    ),
                ),
                (
                    "asker",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="owner_ask_messages",
                        to="ops.operator",
                    ),
                ),
                (
                    "deferred_question",
                    models.ForeignKey(
                        blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to="core.deferredquestion"
                    ),
                ),
                (
                    "pending_chat_injection",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="owner_ask_messages",
                        to="core.pendingchatinjection",
                    ),
                ),
            ],
            options={
                "ordering": ("captured_at", "pk"),
            },
        ),
        migrations.CreateModel(
            name="OwnerAskVersion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("number", models.PositiveIntegerField()),
                ("text", models.TextField(blank=True, default="")),
                ("summary", models.CharField(blank=True, default="", max_length=240)),
                ("text_sha256", models.CharField(max_length=64)),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("original", "Original"),
                            ("narrow", "Narrow"),
                            ("defer", "Defer"),
                            ("reword", "Reword"),
                            ("restatement", "Restatement"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[("in_force", "In Force"), ("proposed", "Proposed"), ("superseded", "Superseded")],
                        max_length=16,
                    ),
                ),
                (
                    "author",
                    models.CharField(choices=[("owner", "Owner"), ("agent", "Agent"), ("loop", "Loop")], max_length=16),
                ),
                ("accepted_proof_ref", models.CharField(blank=True, default="", max_length=255)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ask",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name="versions", to="ops.ownerask"
                    ),
                ),
                (
                    "message",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="versions",
                        to="ops.owneraskmessage",
                    ),
                ),
            ],
            options={
                "ordering": ("ask_id", "number"),
            },
        ),
        migrations.CreateModel(
            name="RunGrantDelivery",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("token_hash", models.CharField(blank=True, db_index=True, max_length=64)),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("minted", "Minted"),
                            ("delivered", "Delivered"),
                            ("deferred", "Deferred"),
                            ("not_delivered", "Not Delivered"),
                            ("ran_without_grant", "Ran Without Grant"),
                        ],
                        max_length=24,
                    ),
                ),
                ("reason", models.TextField(blank=True)),
                ("recorded_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("delivered_at", models.DateTimeField(blank=True, null=True)),
                (
                    "attempt",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="grant_deliveries",
                        to="core.taskattempt",
                    ),
                ),
                (
                    "task",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="grant_deliveries", to="core.task"
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "run grant deliveries",
            },
        ),
        migrations.CreateModel(
            name="SmokeRunScore",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("run", models.CharField(max_length=128, unique=True)),
                ("instance", models.CharField(blank=True, default="", max_length=64)),
                ("image", models.CharField(blank=True, default="", max_length=255)),
                ("score", models.PositiveSmallIntegerField()),
                ("verdict", models.CharField(max_length=16)),
                ("checks", models.FloatField()),
                ("efficiency", models.FloatField()),
                ("stability", models.FloatField()),
                ("autonomy", models.FloatField()),
                ("delivery", models.FloatField()),
                ("coverage", models.FloatField(default=0.0)),
                ("no_baseline", models.BooleanField(default=False)),
                ("over_cost_ceiling", models.BooleanField(default=False)),
                ("recipe_sha", models.CharField(max_length=64)),
                ("cost_usd", models.FloatField(default=0.0)),
                ("estimated_share", models.FloatField(default=0.0)),
                ("tokens", models.BigIntegerField(default=0)),
                ("hours", models.FloatField(default=0.0)),
                ("worked", models.PositiveIntegerField(default=0)),
                ("failed", models.PositiveIntegerField(default=0)),
                ("blocked", models.PositiveIntegerField(default=0)),
                ("not_testable", models.PositiveIntegerField(default=0)),
            ],
            options={
                "ordering": ["-created_at", "-pk"],
                "indexes": [models.Index(fields=["instance", "created_at"], name="smoke_score_instance_idx")],
            },
        ),
        migrations.CreateModel(
            name="UserSecret",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("gitlab", "gitlab"),
                            ("github", "github"),
                            ("claude", "claude"),
                            ("anthropic", "anthropic"),
                            ("slack", "slack"),
                            ("notion", "notion"),
                            ("microsoft", "microsoft"),
                            ("gitlab-consent", "gitlab-consent"),
                        ],
                        max_length=16,
                    ),
                ),
                ("label", models.CharField(blank=True, default="", max_length=64)),
                ("container_id", models.CharField(max_length=255, unique=True)),
                ("fingerprint", models.CharField(max_length=12)),
                ("version", models.CharField(blank=True, default="", max_length=32)),
                (
                    "state",
                    models.CharField(
                        choices=[("active", "Active"), ("removed", "Removed")], default="active", max_length=16
                    ),
                ),
                ("removed_at", models.DateTimeField(blank=True, null=True)),
                ("plugged_by", models.CharField(blank=True, default="", max_length=255)),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("updated", models.DateTimeField(auto_now=True)),
                (
                    "operator",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name="user_secrets", to="ops.operator"
                    ),
                ),
            ],
            options={
                "ordering": ("kind", "label"),
            },
        ),
        migrations.CreateModel(
            name="CriticItemWaiver",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("slug", models.CharField(max_length=64)),
                ("approved_by", models.CharField(max_length=255)),
                ("why", models.TextField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "question",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="core.deferredquestion",
                    ),
                ),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="critic_item_waivers",
                        to="core.ticket",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("ticket", "slug"), name="uniq_critic_item_waiver_ticket_slug")
                ],
            },
        ),
        migrations.CreateModel(
            name="ForgeWrite",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("method", models.CharField(max_length=8)),
                ("kind", models.CharField(max_length=32)),
                ("project_id", models.PositiveBigIntegerField(blank=True, null=True)),
                ("project_path", models.CharField(blank=True, default="", max_length=512)),
                ("item_kind", models.CharField(blank=True, default="", max_length=16)),
                ("item_iid", models.PositiveIntegerField(blank=True, null=True)),
                ("url", models.CharField(blank=True, default="", max_length=1024)),
                ("run_id", models.CharField(blank=True, default="", max_length=255)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("reserved", "Reserved"),
                            ("landed", "Landed"),
                            ("failed", "Failed"),
                            ("refused", "Refused"),
                            ("chosen", "Chosen"),
                        ],
                        default="reserved",
                        max_length=16,
                    ),
                ),
                ("reason", models.TextField(blank=True, default="")),
                ("identity_kind", models.CharField(blank=True, default="", max_length=32)),
                ("account", models.CharField(blank=True, default="", max_length=255)),
                ("rung", models.PositiveSmallIntegerField(blank=True, null=True)),
                ("fingerprint", models.CharField(blank=True, default="", max_length=16)),
                ("logged_at", models.DateTimeField(blank=True, null=True)),
                (
                    "send_audit",
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="forge_write",
                        to="core.sendaudit",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["project_id", "item_kind", "item_iid", "created_at"],
                        name="ops_forgewr_project_471d3d_idx",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="IntakeRefusalNotice",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("issue_url", models.URLField(max_length=512)),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("unregistered_assignee", "Unregistered Assignee"),
                            ("unrouted", "Unrouted"),
                            ("foreign_loop_label", "Foreign Loop Label"),
                        ],
                        max_length=32,
                    ),
                ),
                ("subject", models.CharField(blank=True, default="", max_length=255)),
                ("detail", models.CharField(blank=True, default="", max_length=512)),
                ("comment_id", models.PositiveBigIntegerField(default=0)),
                ("comment_refusal", models.CharField(blank=True, default="", max_length=512)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "question",
                    models.ForeignKey(
                        blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to="core.deferredquestion"
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("issue_url", "kind", "subject"), name="unique_intake_refusal_notice"
                    )
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="operator",
            constraint=models.UniqueConstraint(
                django.db.models.functions.text.Lower("gitlab_handle"), name="unique_operator_gitlab_handle"
            ),
        ),
        migrations.AddConstraint(
            model_name="operator",
            constraint=models.UniqueConstraint(
                condition=models.Q(("holds_merge_pool", True)),
                fields=("holds_merge_pool",),
                name="one_merge_pool_holder",
            ),
        ),
        migrations.AddConstraint(
            model_name="ownerask",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("asker__isnull", False), ("origin", "owner")),
                    models.Q(models.Q(("origin", "owner"), _negated=True), ("asker__isnull", True)),
                    _connector="OR",
                ),
                name="owner_ask_only_an_owner_ask_has_an_asker",
            ),
        ),
        migrations.AddConstraint(
            model_name="ownerask",
            constraint=models.UniqueConstraint(
                condition=models.Q(("origin_key", ""), _negated=True),
                fields=("origin_key",),
                name="owner_ask_origin_key_is_unique",
            ),
        ),
        migrations.AddConstraint(
            model_name="ownerask",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("origin", "owner"), _negated=True),
                    models.Q(("due_at__isnull", True), ("condition", ""), ("role", ""), ("why_summary", "")),
                    _connector="OR",
                ),
                name="owner_ask_only_an_obligation_carries_a_deferral",
            ),
        ),
        migrations.AddConstraint(
            model_name="ownerask",
            constraint=models.CheckConstraint(
                condition=models.Q(("condition", ""), ("due_at__isnull", False), _connector="OR"),
                name="owner_ask_a_condition_has_a_due_day",
            ),
        ),
        migrations.AddConstraint(
            model_name="owneraskdispatch",
            constraint=models.UniqueConstraint(
                fields=("ask", "step", "generation"), name="owner_ask_one_worker_per_step_generation"
            ),
        ),
        migrations.AddConstraint(
            model_name="owneraskevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("kind", "transition"), _negated=True),
                    models.Q(("from_state", "asked"), ("to_state", "planned")),
                    models.Q(("from_state", "planned"), ("to_state", "in_flight")),
                    models.Q(("from_state", "in_flight"), ("to_state", "delivered")),
                    models.Q(("from_state", "delivered"), ("to_state", "acknowledged")),
                    models.Q(("from_state", "asked"), ("to_state", "withdrawn")),
                    models.Q(("from_state", "planned"), ("to_state", "withdrawn")),
                    models.Q(("from_state", "in_flight"), ("to_state", "withdrawn")),
                    models.Q(("from_state", "delivered"), ("to_state", "withdrawn")),
                    _connector="OR",
                ),
                name="owner_ask_transition_is_an_allowed_edge",
            ),
        ),
        migrations.AddConstraint(
            model_name="owneraskevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("kind", "transition"), ("to_state", "delivered"), _negated=True),
                    models.Q(
                        ("ref_kind__in", ("forge_mr", "file", "snippet", "condition")),
                        models.Q(("observed", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="owner_ask_delivered_needs_a_read_back",
            ),
        ),
        migrations.AddConstraint(
            model_name="owneraskevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("kind", "transition"), ("to_state__in", ("acknowledged", "withdrawn")), _negated=True),
                    models.Q(("actor", "owner"), ("ref_kind__in", ("card", "owner_message", "grant"))),
                    models.Q(
                        ("actor", "loop"),
                        ("ref_kind__in", ("forge_mr", "file", "snippet", "condition")),
                        ("to_state", "acknowledged"),
                        models.Q(("observed", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="owner_ask_only_the_owner_closes_an_ask",
            ),
        ),
        migrations.AddConstraint(
            model_name="owneraskmessage",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("disposition", "filed"), _negated=True), ("ask__isnull", False), _connector="OR"
                ),
                name="owner_ask_message_filed_names_its_ask",
            ),
        ),
        migrations.AddConstraint(
            model_name="owneraskmessage",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("disposition", "card_answer"), _negated=True),
                    ("deferred_question__isnull", False),
                    _connector="OR",
                ),
                name="owner_ask_message_card_answer_names_its_card",
            ),
        ),
        migrations.AddConstraint(
            model_name="owneraskmessage",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("disposition", "not_an_ask"), _negated=True),
                    models.Q(("disposition_reason", ""), _negated=True),
                    _connector="OR",
                ),
                name="owner_ask_message_not_an_ask_gives_a_reason",
            ),
        ),
        migrations.AddConstraint(
            model_name="owneraskversion",
            constraint=models.UniqueConstraint(fields=("ask", "number"), name="owner_ask_version_number_is_unique"),
        ),
        migrations.AddConstraint(
            model_name="owneraskversion",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "in_force")), fields=("ask",), name="owner_ask_has_one_version_in_force"
            ),
        ),
        migrations.AddConstraint(
            model_name="owneraskversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("status", "in_force"), _negated=True),
                    ("author", "owner"),
                    models.Q(("accepted_proof_ref", ""), _negated=True),
                    models.Q(("kind", "original"), ("number", 1)),
                    _connector="OR",
                ),
                name="owner_ask_agent_version_in_force_needs_the_owners_word",
            ),
        ),
        migrations.AddConstraint(
            model_name="owneraskversion",
            constraint=models.CheckConstraint(
                condition=models.Q(models.Q(("author", "owner"), _negated=True), ("text", ""), _connector="OR"),
                name="owner_ask_owner_version_holds_no_words",
            ),
        ),
        migrations.AddConstraint(
            model_name="usersecret",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        ("gitlab", "github", "claude", "anthropic", "slack", "notion", "microsoft", "gitlab-consent"),
                    )
                ),
                name="user_secret_known_kind",
            ),
        ),
        migrations.AddConstraint(
            model_name="usersecret",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("kind__in", ["anthropic", "claude"]), ("label__gt", "")),
                    models.Q(models.Q(("kind__in", ["anthropic", "claude"]), _negated=True), ("label", "")),
                    _connector="OR",
                ),
                name="user_secret_label_fits_kind",
            ),
        ),
        migrations.RunSQL(
            sql=[statement for guard in GUARDS for statement in guard.statements()],
            reverse_sql=[statement for guard in reversed(GUARDS) for statement in guard.reversal()],
        ),
    ]
