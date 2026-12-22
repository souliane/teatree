# The start of core's migrations for a new PostgreSQL control database, made from the current models. Its last
# operation seeds the rows a new database begins with: the default loops, the arch_review prompt and the off preset.

import datetime

import django.core.validators
import django.db.models.deletion
import django.db.models.functions.text
import django.utils.timezone
import django_fsm
from django.conf import settings
from django.db import migrations, models

import teatree.core.models.loop_preset

_PROMPT_ROWS = (
    {
        "name": "arch_review",
        "body": "Run an architectural review of the codebase using the architectural-review skill. Dispatch a sub-agent "
        "that loads /t3:architectural-review and performs a holistic, codebase-wide architectural review, "
        "surfacing findings as the skill prescribes.",
        "params": [],
        "description": "Dispatches a sub-agent at 04:00 to run a holistic, codebase-wide architectural review via the "
        "architectural-review skill; the scanner enforces a 168-hour cadence and a 25-merge backstop, so "
        "this row is only how often that gate is CHECKED — and, because a failed review leaves that clock "
        "untouched, how soon a failed one retries.",
        "overlay": "",
    },
)

_MODE_ROWS = (
    {
        "name": "off",
        "description": "Completely off. Nothing reaps stacks, nothing answers Slack — recovery is SSH, docker or "
        "django-admin, and the switch reports what it strands.",
        "entries": {
            "arch_review": False,
            "backlog_sweep": False,
            "db_backup": False,
            "directive_loop": False,
            "dispatch": False,
            "dogfood": False,
            "dream": False,
            "followup": False,
            "docs_refresh": False,
            "housekeeping": False,
            "inbox": False,
            "issue_implementer": False,
            "news": False,
            "resource_pressure": False,
            "review": False,
            "ship": False,
            "snapshot_warmer": False,
            "tickets": False,
            "devops_thread": False,
            "evals": False,
        },
        "allowed_actions": [],
    },
)

_LOOP_ROWS = (
    {
        "name": "inbox",
        "prompt": None,
        "script": "src/teatree/loops/inbox/loop.py",
        "run_in_sub_agent": True,
        "description": "Drains inbound Slack mentions, DMs, review-intent and RED-CARD reactions (plus the Notion view) "
        "into the DB every 1m and routes them.",
        "overlay": "",
        "delay_seconds": 60,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "resource_pressure",
        "prompt": None,
        "script": "src/teatree/loops/resource_pressure/loop.py",
        "run_in_sub_agent": True,
        "description": "Auto-frees host disk and RAM when they cross the pressure threshold; checks every 1m on its own "
        "~5m internal cadence.",
        "overlay": "",
        "delay_seconds": 60,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "snapshot_warmer",
        "prompt": None,
        "script": "src/teatree/loops/snapshot_warmer/loop.py",
        "run_in_sub_agent": True,
        "description": "Refreshes each overlay-declared reference DB's DSLR snapshot out-of-band once a day so a "
        "ticket-critical-path provision never pays the slow restore+migrate path.",
        "overlay": "",
        "delay_seconds": 86400,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "dispatch",
        "prompt": None,
        "script": "src/teatree/loops/dispatch/loop.py",
        "run_in_sub_agent": True,
        "description": "Runs the always-on global scanners every 5m: dispatches pending headless Tasks to phase "
        "sub-agents, ingests incoming events, redelivers undelivered notifies, and posts owner questions.",
        "overlay": "",
        "delay_seconds": 300,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "tickets",
        "prompt": None,
        "script": "src/teatree/loops/tickets/loop.py",
        "run_in_sub_agent": True,
        "description": "Scans the local Ticket DB and each code host every 5m — surfacing active and stale tickets, "
        "dispositioning issues, and marking completed ones.",
        "overlay": "",
        "delay_seconds": 300,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "review",
        "prompt": None,
        "script": "src/teatree/loops/review/loop.py",
        "run_in_sub_agent": True,
        "description": "Reviews open PRs every 5m and posts inline findings via t3:reviewer — your OWN PRs always (per-SHA "
        "deduped), plus colleague-authored PRs when admit_colleague_prs_to_board is on. The away-gate never "
        "skips it (colleague_facing = false), so self-review keeps going while the owner is unreachable.",
        "overlay": "",
        "delay_seconds": 300,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "ship",
        "prompt": None,
        "script": "src/teatree/loops/ship/loop.py",
        "run_in_sub_agent": True,
        "description": "Sweeps your own-authored + same-repo open PRs every 5m: folds in approvals/CI, arms the cold "
        "review, and executes the keystone merge (consumes the control plane's MergeClear). Runs under "
        "autonomous_away so the merge path never starves.",
        "overlay": "",
        "delay_seconds": 300,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "followup",
        "prompt": None,
        "script": "src/teatree/loops/followup/loop.py",
        "run_in_sub_agent": True,
        "description": "Intakes newly-assigned issues (auto-starting ready ones) and fires the review-request nag every "
        "30m.",
        "overlay": "",
        "delay_seconds": 1800,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": True,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "issue_implementer",
        "prompt": None,
        "script": "src/teatree/loops/issue_implementer/loop.py",
        "run_in_sub_agent": True,
        "description": "Discovers and claims admitted backlog issues to auto-implement, kicking off the maker pipeline; "
        "every 30m. The active preset decides whether it runs.",
        "overlay": "",
        "delay_seconds": 1800,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "housekeeping",
        "prompt": None,
        "script": "src/teatree/loops/housekeeping/loop.py",
        "run_in_sub_agent": True,
        "description": "Fast-forwards the editable teatree and overlay installs (self-update), pulls each overlay's main "
        "clone, and reconciles the ticket board against forge truth, hourly.",
        "overlay": "",
        "delay_seconds": 3600,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "arch_review",
        "prompt": "arch_review",
        "script": "",
        "run_in_sub_agent": True,
        "description": "Dispatches a sub-agent at 04:00 to run a holistic, codebase-wide architectural review via the "
        "architectural-review skill; the scanner enforces a 168-hour cadence and a 25-merge backstop, so "
        "this row is only how often that gate is CHECKED — and, because a failed review leaves that clock "
        "untouched, how soon a failed one retries.",
        "overlay": "",
        "delay_seconds": 86400,
        "daily_at": datetime.time(4, 0),
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "dogfood",
        "prompt": None,
        "script": "src/teatree/loops/dogfood/loop.py",
        "run_in_sub_agent": True,
        "description": "Runs the overlay provisioning smoke test once a day to catch broken worktree setup.",
        "overlay": "",
        "delay_seconds": 86400,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "db_backup",
        "prompt": None,
        "script": "src/teatree/loops/db_backup/loop.py",
        "run_in_sub_agent": True,
        "description": "Backs up teatree's own control DB at 02:00 and prunes past the keep-last-N-days retention; this "
        "row IS the cadence.",
        "overlay": "",
        "delay_seconds": 86400,
        "daily_at": datetime.time(2, 0),
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "backlog_sweep",
        "prompt": None,
        "script": "src/teatree/loops/backlog_sweep/loop.py",
        "run_in_sub_agent": True,
        "description": "Groups the backlog daily — bundles related issues into an existing host and closes nothing for "
        "real; this row plus the active preset are the switch, gated by ask_before_backlog_sweep_closes.",
        "overlay": "",
        "delay_seconds": 86400,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "news",
        "prompt": None,
        "script": "src/teatree/loops/news/loop.py",
        "run_in_sub_agent": True,
        "description": "Fires the daily news-scan task at 08:00 to surface relevant external releases and improvement "
        "ideas.",
        "overlay": "",
        "delay_seconds": 86400,
        "daily_at": datetime.time(8, 0),
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "dream",
        "prompt": None,
        "script": "src/teatree/loops/dream/loop.py",
        "run_in_sub_agent": True,
        "description": "Runs the nightly memory-consolidation pass at 03:00 — cross-link, merge, reindex MEMORY.md, decay "
        "— off the live tick.",
        "overlay": "",
        "delay_seconds": 86400,
        "daily_at": datetime.time(3, 0),
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "directive_loop",
        "prompt": None,
        "script": "src/teatree/loops/directive_loop/loop.py",
        "run_in_sub_agent": True,
        "description": "Hourly, off the live tick: interprets captured owner directives up to 25 per pass and stops at the "
        "human ratify gate, then advances one ratified directive one step (implement, configure, verify, "
        "keep-only-if-verified, else human-asked revert); the execution arc additionally needs trusted "
        "score signals.",
        "overlay": "",
        "delay_seconds": 3600,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "docs_refresh",
        "prompt": None,
        "script": "src/teatree/loops/docs_refresh/loop.py",
        "run_in_sub_agent": True,
        "description": "Refreshes at most five possibly stale documentation pages through writing-docs and the normal "
        "draft PR path; an empty stale set runs no model.",
        "overlay": "",
        "delay_seconds": 604800,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "devops_thread",
        "prompt": None,
        "script": "src/teatree/loops/devops_thread/loop.py",
        "run_in_sub_agent": True,
        "description": "Retired; a later migration removes this row.",
        "overlay": "",
        "delay_seconds": 3600,
        "daily_at": None,
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": True,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
    {
        "name": "evals",
        "prompt": None,
        "script": "src/teatree/loops/evals/loop.py",
        "run_in_sub_agent": True,
        "description": "Runs the behavioral evals at 05:00 on the factory, never in a CI job: the full baseline on "
        "Mondays, the clean-room smoke shard the other days; results go to the eval history, and a red or "
        "empty run is reported once to the admin channel.",
        "overlay": "",
        "delay_seconds": 86400,
        "daily_at": datetime.time(5, 0),
        "enabled": None,
        "override_reason": "",
        "override_set_at": None,
        "override_expected_lift_at": None,
        "colleague_facing": False,
        "last_run_at": None,
        "woken_at": None,
        "last_attempt_at": None,
        "consecutive_deadline_kills": 0,
        "idle_cpu_seconds": None,
        "busy_cpu_seconds": None,
    },
)


# (model, rows, {fk field: (parent model, parent natural key)}), parents first; each row takes the next id.
_SEED = (
    ("Prompt", _PROMPT_ROWS, {}),
    ("Mode", _MODE_ROWS, {}),
    ("Loop", _LOOP_ROWS, {"prompt": ("Prompt", "name")}),
)


def _seed_defaults(apps, schema_editor):
    alias = schema_editor.connection.alias
    for model_name, rows, fks in _SEED:
        model = apps.get_model("core", model_name)
        for row in rows:
            fields = dict(row)
            name = fields.pop("name")
            for field, (parent_name, parent_key) in fks.items():
                if fields[field] is not None:
                    parent = apps.get_model("core", parent_name)
                    fields[field] = parent.objects.using(alias).get(**{parent_key: fields[field]})
            model.objects.using(alias).get_or_create(name=name, defaults=fields)


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="AnthropicTokenUsage",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("pass_path", models.CharField(max_length=255, unique=True)),
                ("organization_id", models.CharField(blank=True, default="", max_length=255)),
                ("utilization_5h", models.FloatField(blank=True, default=None, null=True)),
                ("utilization_7d", models.FloatField(blank=True, default=None, null=True)),
                ("status_5h", models.CharField(blank=True, default="", max_length=64)),
                ("status_7d", models.CharField(blank=True, default="", max_length=64)),
                ("reset_5h", models.DateTimeField(blank=True, null=True)),
                ("reset_7d", models.DateTimeField(blank=True, null=True)),
                ("checked_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("valid_until", models.DateTimeField()),
                ("token_fingerprint", models.CharField(blank=True, default="", max_length=64)),
                ("unread_since", models.DateTimeField(blank=True, default=None, null=True)),
                ("exhausted_since", models.DateTimeField(blank=True, default=None, null=True)),
            ],
            options={
                "db_table": "teatree_anthropic_token_usage",
                "ordering": ["pass_path"],
            },
        ),
        migrations.CreateModel(
            name="AssessSweepRun",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64, unique=True)),
                ("last_run_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_assess_sweep_run",
            },
        ),
        migrations.CreateModel(
            name="DbApproval",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("op", models.CharField(max_length=64)),
                ("tenant", models.CharField(max_length=255)),
                ("approver_id", models.CharField(max_length=255)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("consumed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_db_approval",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="DeferredQuestion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("question", models.TextField()),
                (
                    "audience",
                    models.CharField(
                        choices=[("owner_question", "Owner question"), ("internal", "Internal")],
                        db_index=True,
                        default="owner_question",
                        max_length=16,
                    ),
                ),
                ("evidence", models.JSONField(blank=True, default=dict)),
                ("options_json", models.TextField(blank=True, default="")),
                ("session_id", models.CharField(blank=True, default="", max_length=255)),
                ("tool_use_id", models.CharField(blank=True, default="", max_length=255)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("answered_at", models.DateTimeField(blank=True, null=True)),
                ("answer_text", models.TextField(blank=True, default="")),
                ("dismissed_at", models.DateTimeField(blank=True, null=True)),
                ("dismissed_reason", models.TextField(blank=True, default="")),
                ("slack_ts", models.CharField(blank=True, default="", max_length=64)),
                ("slack_channel", models.CharField(blank=True, default="", max_length=64)),
                ("topic_key", models.CharField(blank=True, db_index=True, default="", max_length=80)),
                ("thread_ts", models.CharField(blank=True, default="", max_length=64)),
                ("options_hash", models.CharField(blank=True, default="", max_length=64)),
                ("dedupe_marker", models.CharField(blank=True, db_index=True, default="", max_length=96)),
                ("generation", models.PositiveIntegerField(default=0)),
                ("run_id", models.CharField(blank=True, default="", max_length=255)),
                (
                    "resolved_via",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("", "Unresolved"),
                            ("slack", "Slack reply"),
                            ("local", "Local CLI"),
                            ("stale", "Stale"),
                            ("policy", "Policy auto-answer"),
                            ("agent", "Agent surface"),
                            ("operator", "Operator session"),
                            ("person", "Registered person who is not an admin"),
                        ],
                        default="",
                        max_length=8,
                    ),
                ),
                ("applied_at", models.DateTimeField(blank=True, null=True)),
                ("escalated_at", models.DateTimeField(blank=True, null=True)),
                ("escalation_count", models.PositiveIntegerField(default=0)),
                ("composed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_deferred_question",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="DreamQaProbe",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("probe_key", models.CharField(max_length=64, unique=True)),
                ("question", models.TextField()),
                ("expected_answer", models.TextField()),
                ("source_memory_path", models.CharField(blank=True, default="", max_length=512)),
                ("scope", models.CharField(blank=True, default="", max_length=512)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("last_pass_rate", models.FloatField(default=0.0)),
                ("pass_count", models.PositiveIntegerField(default=0)),
                ("run_count", models.PositiveIntegerField(default=0)),
                ("is_prior_session", models.BooleanField(default=False)),
            ],
            options={
                "db_table": "teatree_dream_qa_probe",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="DreamRunMarker",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(default="dream", max_length=64, unique=True)),
                ("last_succeeded_at", models.DateTimeField(blank=True, null=True)),
                ("last_attempted_at", models.DateTimeField(blank=True, null=True)),
                ("distill_cursor", models.PositiveIntegerField(default=0)),
                ("last_outcome", models.CharField(blank=True, default="", max_length=32)),
                ("last_failure_detail", models.TextField(blank=True, default="")),
                ("slack_dm_watermark", models.PositiveBigIntegerField(db_default=0, default=0)),
                ("card_watermark", models.DateTimeField(blank=True, null=True)),
                ("queue_failure", models.TextField(blank=True, db_default="", default="")),
            ],
            options={
                "db_table": "teatree_dream_run_marker",
            },
        ),
        migrations.CreateModel(
            name="E2EBypassApproval",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("head_sha", models.CharField(max_length=64)),
                ("approver_id", models.CharField(max_length=255)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("consumed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_e2e_bypass_approval",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="FactoryFigures",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("worker", models.CharField(max_length=255, unique=True)),
                ("published_at", models.DateTimeField()),
                ("figures", models.JSONField()),
            ],
            options={
                "verbose_name_plural": "factory figures",
                "db_table": "teatree_factory_figures",
            },
        ),
        migrations.CreateModel(
            name="InstructionComplianceSnapshot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("instructions_observed", models.PositiveIntegerField(default=0)),
                ("violations", models.PositiveIntegerField(default=0)),
                ("recurrences_count", models.PositiveIntegerField(default=0)),
                ("compliance_rate", models.FloatField(default=1.0)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "teatree_instruction_compliance_snapshot",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="IntakeScanCursor",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64, unique=True)),
                ("last_issue_url", models.URLField(blank=True, default="", max_length=512)),
                ("last_issue_created_at", models.DateTimeField(blank=True, null=True)),
                ("examined_issue_urls", models.JSONField(blank=True, default=list)),
                ("consecutive_incomplete_passes", models.PositiveIntegerField(default=0)),
                ("last_incomplete_at", models.DateTimeField(blank=True, null=True)),
                ("last_complete_at", models.DateTimeField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "verbose_name": "intake scan cursor",
                "db_table": "teatree_intake_scan_cursor",
            },
        ),
        migrations.CreateModel(
            name="KnownIssue",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("fingerprint", models.CharField(max_length=255, unique=True)),
                ("overlay", models.CharField(blank=True, default="", max_length=100)),
                ("kind", models.CharField(blank=True, default="", max_length=64)),
                (
                    "severity",
                    models.CharField(
                        choices=[("critical", "Critical"), ("error", "Error"), ("warning", "Warning")],
                        default="warning",
                        max_length=16,
                    ),
                ),
                ("summary", models.CharField(max_length=500)),
                ("evidence_url", models.CharField(blank=True, default="", max_length=1000)),
                (
                    "source",
                    models.CharField(
                        choices=[("auto", "Auto-derived"), ("manual", "Manual")], default="auto", max_length=8
                    ),
                ),
                ("auto_resolve", models.BooleanField(default=True)),
                ("first_seen", models.DateTimeField(default=django.utils.timezone.now)),
                ("last_seen", models.DateTimeField(default=django.utils.timezone.now)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("dismissed_at", models.DateTimeField(blank=True, null=True)),
                ("day_count", models.PositiveIntegerField(db_default=0, default=0)),
                ("counted_on", models.DateField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_known_issue",
                "ordering": ["severity", "first_seen"],
            },
        ),
        migrations.CreateModel(
            name="LivePostApproval",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("mr_url", models.CharField(max_length=512)),
                ("slack_ts", models.CharField(max_length=64)),
                ("slack_user_id", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("consumed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_live_post_approval",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="LoopLease",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=128, unique=True)),
                ("owner", models.CharField(blank=True, max_length=255)),
                ("session_id", models.CharField(blank=True, default="", max_length=255)),
                ("owner_pid", models.IntegerField(blank=True, default=None, null=True)),
                ("owner_pid_namespace", models.CharField(blank=True, db_default="", default="", max_length=128)),
                ("acquired_at", models.DateTimeField(blank=True, null=True)),
                ("last_acquired_at", models.DateTimeField(blank=True, null=True)),
                ("lease_expires_at", models.DateTimeField(blank=True, null=True)),
                (
                    "driver",
                    models.CharField(
                        blank=True,
                        choices=[("loop_runner", "Loop Runner"), ("external", "External")],
                        default="",
                        max_length=16,
                    ),
                ),
                ("generation", models.PositiveIntegerField(default=0)),
            ],
            options={
                "db_table": "teatree_loop_lease",
            },
        ),
        migrations.CreateModel(
            name="LoopState",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=64, unique=True)),
                (
                    "status",
                    models.CharField(
                        choices=[("enabled", "Enabled"), ("paused", "Paused"), ("disabled", "Disabled")],
                        default="enabled",
                        max_length=16,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "teatree_loop_state",
                "ordering": ["name"],
            },
        ),
        migrations.CreateModel(
            name="Mode",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.SlugField(max_length=64, unique=True)),
                ("description", models.TextField(blank=True, default="")),
                ("entries", models.JSONField(default=dict)),
                (
                    "allowed_actions",
                    models.JSONField(
                        blank=True, default=list, validators=[teatree.core.models.loop_preset.validate_allowed_actions]
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "teatree_loop_preset",
                "ordering": ["name"],
            },
        ),
        migrations.CreateModel(
            name="ModeOverride",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("preset_name", models.CharField(max_length=64)),
                ("expected_lift_at", models.DateTimeField(blank=True, null=True)),
                ("reason", models.TextField()),
                ("set_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "teatree_loop_preset_override",
                "ordering": ["-set_at"],
            },
        ),
        migrations.CreateModel(
            name="ModeSchedule",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.SlugField(max_length=64, unique=True)),
                ("description", models.TextField(blank=True, default="")),
                ("timezone", models.CharField(blank=True, default="", max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "teatree_loop_schedule",
                "ordering": ["name"],
            },
        ),
        migrations.CreateModel(
            name="OnBehalfApproval",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("target", models.CharField(max_length=512)),
                ("action", models.CharField(max_length=64)),
                ("approver_id", models.CharField(max_length=255)),
                ("source", models.CharField(blank=True, db_default="", default="", max_length=255)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("consumed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_on_behalf_approval",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="OwnerGrant",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("quote", models.TextField()),
                ("source", models.CharField(max_length=512)),
                ("quote_found", models.BooleanField(default=False)),
                ("gates", models.JSONField(default=list)),
                ("subject", models.CharField(blank=True, max_length=1024)),
                ("recorded_by", models.CharField(max_length=255)),
                ("said_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_owner_grant",
                "ordering": ["-recorded_at", "-pk"],
            },
        ),
        migrations.CreateModel(
            name="OwnMrStatus",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("pr_url", models.CharField(max_length=500, unique=True)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("head_sha", models.CharField(blank=True, default="", max_length=64)),
                ("ci_status", models.CharField(blank=True, default="", max_length=32)),
                ("pipeline_id", models.CharField(blank=True, default="", max_length=32)),
                ("facts", models.JSONField(blank=True, default=dict)),
                (
                    "decision",
                    models.CharField(
                        choices=[
                            ("no_action", "No action"),
                            ("round_in_flight", "Fix round in flight"),
                            ("owner_card_posted", "Owner card posted"),
                        ],
                        default="no_action",
                        max_length=32,
                    ),
                ),
                ("reason", models.CharField(blank=True, default="", max_length=160)),
                ("red_ticks", models.PositiveIntegerField(default=0)),
                ("last_seen_at", models.DateTimeField()),
            ],
            options={
                "db_table": "teatree_own_mr_status",
            },
        ),
        migrations.CreateModel(
            name="PendingArticleSuggestion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("url", models.URLField(max_length=1024)),
                ("url_hash", models.CharField(max_length=64, unique=True)),
                ("title", models.CharField(blank=True, default="", max_length=512)),
                ("summary", models.TextField(blank=True, default="")),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("approved", "Approved"),
                            ("rejected", "Rejected"),
                            ("filed", "Filed"),
                            ("dropped", "Dropped"),
                        ],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("issue_url", models.URLField(blank=True, default="", max_length=1024)),
                ("decision_reason", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("decided_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_pending_article_suggestion",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="PendingTriageRecommendation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("issue_url", models.URLField(max_length=1024)),
                ("url_hash", models.CharField(max_length=64, unique=True)),
                ("title", models.CharField(blank=True, default="", max_length=512)),
                ("verdict", models.CharField(blank=True, default="", max_length=16)),
                ("suggested_labels", models.JSONField(blank=True, default=list)),
                ("priority", models.CharField(blank=True, default="", max_length=32)),
                ("duplicate_of", models.URLField(blank=True, default="", max_length=1024)),
                ("rationale", models.TextField(blank=True, default="")),
                (
                    "status",
                    models.CharField(
                        choices=[("pending", "Pending"), ("approved", "Approved"), ("rejected", "Rejected")],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("action_taken", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("decided_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_pending_triage_recommendation",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="ProjectLearning",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("repo_slug", models.CharField(db_index=True, max_length=300, unique=True)),
                ("content", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "teatree_project_learning",
                "ordering": ["repo_slug"],
            },
        ),
        migrations.CreateModel(
            name="Prompt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=64, unique=True)),
                ("body", models.TextField(blank=True)),
                ("params", models.JSONField(blank=True, default=list)),
                ("description", models.TextField(blank=True, default="")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "teatree_prompt",
                "ordering": ["name"],
            },
        ),
        migrations.CreateModel(
            name="PullMainCloneMarker",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("repo_label", models.CharField(max_length=128, unique=True)),
                ("repo_path", models.CharField(blank=True, default="", max_length=512)),
                ("last_outcome", models.CharField(blank=True, default="", max_length=16)),
                ("last_reason", models.CharField(blank=True, default="", max_length=200)),
                ("last_pulled_sha", models.CharField(blank=True, default="", max_length=64)),
                ("last_pull_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_pull_main_clone_marker",
                "ordering": ["-last_pull_at"],
            },
        ),
        migrations.CreateModel(
            name="ResourcePressureMarker",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("singleton", models.BooleanField(default=True, unique=True)),
                ("last_run_at", models.DateTimeField(blank=True, null=True)),
                ("last_disk_free_gb", models.FloatField(blank=True, null=True)),
                ("last_disk_inodes_free_percent", models.FloatField(blank=True, null=True)),
                ("last_ram_avail_gb", models.FloatField(blank=True, null=True)),
                ("last_freed_at", models.DateTimeField(blank=True, null=True)),
                ("last_artifact_sweep_at", models.DateTimeField(blank=True, null=True)),
                ("consecutive_critical", models.IntegerField(default=0)),
                ("last_warn_dm_at", models.DateTimeField(blank=True, null=True)),
                ("last_plan", models.TextField(blank=True, default="")),
                ("disk_reclaim_cursor", models.PositiveSmallIntegerField(default=0)),
                ("disk_reclaim_worktree_cursor", models.PositiveIntegerField(default=0)),
                ("disk_reclaim_worktree_inflight", models.PositiveIntegerField(blank=True, null=True)),
                ("idle_db_cursor", models.TextField(blank=True, default="")),
                ("scratch_tmp_cursor", models.TextField(blank=True, default="")),
                ("scratch_var_tmp_cursor", models.TextField(blank=True, default="")),
                ("scratch_workspace_cursor", models.TextField(blank=True, default="")),
                ("last_reclaimed_gb", models.FloatField(default=0.0)),
                ("reclaim_blocked_since", models.DateTimeField(blank=True, null=True)),
                ("last_reclaim_notice_at", models.DateTimeField(blank=True, null=True)),
                ("reclaim_notice_attempts", models.PositiveSmallIntegerField(default=0)),
                ("last_artifact_plan", models.TextField(blank=True, default="")),
                ("adaptive_intake_concurrency", models.IntegerField(blank=True, null=True)),
                ("adaptive_intake_recorded_at", models.DateTimeField(blank=True, null=True)),
                ("zero_yield_passes", models.IntegerField(default=0)),
            ],
            options={
                "db_table": "teatree_resource_pressure_marker",
                "ordering": ["-last_run_at"],
            },
        ),
        migrations.CreateModel(
            name="ScanCursor",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("scope", models.CharField(db_column="channel", max_length=64, unique=True)),
                ("last_read", models.CharField(db_column="last_read_ts", max_length=255)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "teatree_broadcast_scan_cursor",
            },
        ),
        migrations.CreateModel(
            name="ScannerFault",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("scanner", models.CharField(max_length=255, unique=True)),
                ("error_class", models.CharField(max_length=128)),
                ("detail", models.CharField(blank=True, max_length=200)),
                ("last_failed_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("healed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_scanner_fault",
            },
        ),
        migrations.CreateModel(
            name="Session",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(max_length=255)),
                ("visited_phases", models.JSONField(blank=True, default=list)),
                ("phase_visits", models.JSONField(blank=True, default=dict)),
                ("started_at", models.DateTimeField(auto_now_add=True)),
                ("ended_at", models.DateTimeField(blank=True, null=True)),
                ("agent_id", models.CharField(blank=True, max_length=255)),
            ],
            options={
                "db_table": "teatree_session",
            },
        ),
        migrations.CreateModel(
            name="StandingGoal",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=200, unique=True)),
                ("check_command", models.TextField()),
                ("active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_standing_goal",
                "ordering": ["created_at"],
            },
        ),
        migrations.CreateModel(
            name="TicketSweepRun",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("run_id", models.CharField(max_length=64, unique=True)),
                ("source", models.CharField(default="interactive", max_length=16)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("started_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("examined_count", models.PositiveIntegerField(default=0)),
                ("external_skipped_count", models.PositiveIntegerField(default=0)),
                ("changed_urls", models.JSONField(default=list)),
            ],
            options={
                "db_table": "teatree_ticket_sweep_run",
                "ordering": ["-started_at"],
            },
        ),
        migrations.CreateModel(
            name="UnshippedWorkRecord",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("checkout_path", models.CharField(max_length=1024, unique=True)),
                ("branch", models.CharField(blank=True, max_length=255)),
                ("overlay", models.CharField(blank=True, max_length=100)),
                ("dirty_paths", models.JSONField(default=list)),
                ("unpushed_commits", models.JSONField(default=list)),
                ("artifact_prefix", models.CharField(blank=True, max_length=1024)),
                ("unreadable", models.TextField(blank=True)),
                ("first_captured_at", models.DateTimeField(auto_now_add=True)),
                ("captured_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "teatree_unshipped_work_record",
                "ordering": ["-captured_at"],
            },
        ),
        migrations.CreateModel(
            name="UsageWindowState",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("lane", models.CharField(blank=True, default="", max_length=16)),
                ("cause", models.CharField(blank=True, default="", max_length=32)),
                ("detected_at", models.DateTimeField()),
                ("resets_at", models.DateTimeField(blank=True, null=True)),
                ("cleared_at", models.DateTimeField(blank=True, null=True)),
                ("probe_count", models.PositiveIntegerField(default=0)),
            ],
            options={
                "db_table": "teatree_usagewindowstate",
            },
        ),
        migrations.CreateModel(
            name="WaitingItem",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("text", models.TextField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_waiting_item",
                "ordering": ["created_at"],
            },
        ),
        migrations.CreateModel(
            name="WorkerGeneration",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("sha", models.CharField(max_length=40, unique=True)),
                ("image", models.CharField(max_length=255)),
                (
                    "state",
                    django_fsm.FSMField(
                        choices=[
                            ("starting", "Starting"),
                            ("active", "Active"),
                            ("draining", "Draining"),
                            ("retired", "Retired"),
                            ("failed", "Failed"),
                        ],
                        default="starting",
                        max_length=16,
                    ),
                ),
                ("started_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("activated_at", models.DateTimeField(blank=True, null=True)),
                ("drain_requested_at", models.DateTimeField(blank=True, null=True)),
                ("drain_deadline", models.DateTimeField(blank=True, null=True)),
                ("retired_at", models.DateTimeField(blank=True, null=True)),
                ("failure_reason", models.TextField(blank=True, default="")),
            ],
            options={
                "db_table": "teatree_worker_generation",
            },
        ),
        migrations.CreateModel(
            name="AgentRouteAvailability",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=128)),
                ("harness", models.CharField(max_length=128)),
                ("provider", models.CharField(blank=True, default="", max_length=128)),
                ("model", models.CharField(max_length=255)),
                ("phase", models.CharField(blank=True, default="", max_length=128)),
                ("unavailable_reason", models.TextField(blank=True, default="")),
                ("observed_at", models.DateTimeField()),
                ("retry_at", models.DateTimeField()),
            ],
            options={
                "verbose_name_plural": "agent route availabilities",
                "db_table": "teatree_agentrouteavailability",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("overlay", "harness", "provider", "model", "phase"),
                        name="uniq_agent_route_availability",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="AnthropicActivePick",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(max_length=32)),
                ("scope", models.CharField(blank=True, default="", max_length=255)),
                ("pass_path", models.CharField(max_length=255)),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_anthropic_active_pick",
                "ordering": ["kind", "scope"],
                "constraints": [
                    models.UniqueConstraint(fields=("kind", "scope"), name="uniq_anthropic_active_pick_kind_scope")
                ],
            },
        ),
        migrations.CreateModel(
            name="AssessFinding",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("repo", models.CharField(max_length=512)),
                ("file_path", models.CharField(max_length=512)),
                ("finding_fingerprint", models.CharField(max_length=128)),
                ("severity", models.CharField(blank=True, default="", max_length=32)),
                ("finding_text", models.TextField(blank=True, default="")),
                ("observed_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("dispatched_task_id", models.CharField(blank=True, default="", max_length=64)),
            ],
            options={
                "db_table": "teatree_assess_finding",
                "ordering": ["-observed_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("repo", "file_path", "finding_fingerprint"), name="uniq_assessfinding_repo_file_fpr"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="BotPing",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("idempotency_key", models.CharField(max_length=255, unique=True)),
                (
                    "kind",
                    models.CharField(
                        choices=[("answer", "Answer"), ("question", "Question"), ("info", "Info")], max_length=16
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("sending", "Sending (delivery claimed, in flight)"),
                            ("sent", "Sent"),
                            ("sent_unverified", "Sent (unconfirmed round-trip read)"),
                            ("noop", "Noop (no backend)"),
                            ("failed", "Failed"),
                            ("expired", "Expired (re-delivery abandoned)"),
                            ("logged", "Logged (internal audience, never DM'd)"),
                            ("pulled", "Pulled (status signal, read on demand)"),
                        ],
                        max_length=16,
                    ),
                ),
                ("audience", models.CharField(blank=True, default="", max_length=32)),
                ("text", models.TextField()),
                ("channel_ref", models.CharField(blank=True, max_length=255)),
                ("posted_ts", models.CharField(blank=True, max_length=64)),
                ("permalink", models.URLField(blank=True, max_length=512)),
                ("error_message", models.TextField(blank=True)),
                (
                    "transport",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("", "Unset (direct notify_user)"),
                            ("primary", "Primary (notify_user)"),
                            ("fallback", "Fallback (direct verified send)"),
                        ],
                        default="",
                        max_length=16,
                    ),
                ),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("factory_wide", models.BooleanField(default=False)),
                ("posted_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_bot_ping",
                "ordering": ["-posted_at"],
                "indexes": [
                    models.Index(fields=["kind", "posted_at"], name="teatree_bot_kind_907077_idx"),
                    models.Index(fields=["status", "posted_at"], name="teatree_bot_status_6d25f1_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="BranchUpdateAttempt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("slug", models.CharField(max_length=255)),
                ("pr_id", models.IntegerField()),
                ("head_sha", models.CharField(max_length=64)),
                ("pr_url", models.URLField(blank=True, default="", max_length=512)),
                ("attempted_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_branch_update_attempt",
                "ordering": ["-attempted_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("slug", "pr_id", "head_sha"), name="uniq_branch_update_attempt_slug_pr_head"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ConfigSetting",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("scope", models.CharField(blank=True, default="", max_length=255)),
                ("key", models.CharField(max_length=255)),
                ("value", models.JSONField(blank=True)),
                ("seeded_by", models.CharField(blank=True, default="", max_length=255)),
                ("written_by", models.CharField(blank=True, default="", max_length=255)),
                ("seed_value", models.JSONField(blank=True, default=None, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "teatree_config_setting",
                "ordering": ["scope", "key"],
                "constraints": [models.UniqueConstraint(fields=("scope", "key"), name="uniq_config_setting_scope_key")],
            },
        ),
        migrations.CreateModel(
            name="ConfigSettingChange",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("scope", models.CharField(blank=True, default="", max_length=255)),
                ("key", models.CharField(max_length=255)),
                ("action", models.CharField(max_length=10)),
                ("old_value", models.JSONField(blank=True, null=True)),
                ("new_value", models.JSONField(blank=True, null=True)),
                ("written_by", models.CharField(max_length=255)),
                ("changed_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "teatree_config_setting_change",
                "indexes": [models.Index(fields=["key", "scope", "changed_at"], name="config_change_lookup")],
            },
        ),
        migrations.CreateModel(
            name="ConsolidatedMemory",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("cluster_key", models.CharField(max_length=64, unique=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("candidate", "Candidate"),
                            ("verified", "Verified"),
                            ("promoted", "Promoted"),
                            ("superseded", "Superseded"),
                            ("expired", "Expired"),
                        ],
                        default="candidate",
                        max_length=16,
                    ),
                ),
                (
                    "disposition",
                    models.CharField(
                        choices=[
                            ("untriaged", "Untriaged"),
                            ("user_specific_keep", "User-specific (keep as memory)"),
                            ("core_gap_needs_ticket", "Core gap (needs ticket)"),
                            ("ticketed", "Ticketed"),
                            ("resolved_retired", "Resolved (retired)"),
                        ],
                        default="untriaged",
                        max_length=24,
                    ),
                ),
                ("rule", models.TextField()),
                ("source_files", models.JSONField(default=list)),
                ("durable_destination", models.CharField(blank=True, default="", max_length=512)),
                ("ticket_url", models.CharField(blank=True, default="", max_length=512)),
                ("is_binding", models.BooleanField(default=False)),
                ("member_count", models.PositiveIntegerField()),
                ("max_member_weight", models.PositiveIntegerField()),
                ("verified_citation", models.TextField(blank=True, default="")),
                ("archive_path", models.CharField(blank=True, default="", max_length=512)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("promoted_at", models.DateTimeField(blank=True, null=True)),
                ("expired_at", models.DateTimeField(blank=True, null=True)),
                (
                    "superseded_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="supersedes",
                        to="core.consolidatedmemory",
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "consolidated memories",
                "db_table": "teatree_consolidated_memory",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="DbAudit",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("op", models.CharField(max_length=64)),
                ("tenant", models.CharField(max_length=255)),
                ("approver_id", models.CharField(max_length=255)),
                ("executed_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "approval",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="audits", to="core.dbapproval"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_db_audit",
                "ordering": ["-executed_at"],
            },
        ),
        migrations.CreateModel(
            name="DeferredQuestionAudit",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("person", models.CharField(blank=True, db_index=True, default="", max_length=180)),
                ("action", models.CharField(max_length=16)),
                ("answer_text", models.TextField(blank=True, default="")),
                ("dismissed_reason", models.TextField(blank=True, default="")),
                ("note", models.TextField(blank=True, default="")),
                ("resolver_id", models.CharField(blank=True, default="", max_length=255)),
                ("resolved_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "question",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="audits", to="core.deferredquestion"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_deferred_question_audit",
                "ordering": ["-resolved_at"],
            },
        ),
        migrations.CreateModel(
            name="DreamTranscriptCursor",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("root", models.CharField(max_length=32)),
                ("relative_path", models.CharField(max_length=1024)),
                ("inode", models.PositiveBigIntegerField(default=0)),
                ("size", models.PositiveBigIntegerField(default=0)),
                ("offset", models.PositiveBigIntegerField(default=0)),
                ("head_digest", models.CharField(blank=True, default="", max_length=64)),
                ("last_dreamed_at", models.DateTimeField()),
            ],
            options={
                "db_table": "teatree_dream_transcript_cursor",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("root", "relative_path"), name="dream_transcript_cursor_one_row_per_file"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="EvalRunRecord",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("started_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("model", models.CharField(max_length=128)),
                ("suite", models.CharField(blank=True, default="", max_length=128)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("max_turns_override", models.IntegerField(blank=True, default=None, null=True)),
                ("is_baseline", models.BooleanField(default=False)),
                ("git_sha", models.CharField(blank=True, default="", max_length=64)),
            ],
            options={
                "db_table": "teatree_eval_run",
                "ordering": ["-started_at"],
                "indexes": [
                    models.Index(fields=["model", "started_at"], name="eval_run_model_started_idx"),
                    models.Index(fields=["is_baseline", "started_at"], name="eval_run_baseline_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="ExternalOutcomeSnapshot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("generated_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("window_days", models.IntegerField(default=0)),
                ("status", models.CharField(default="ok", max_length=16)),
                ("repo_slugs", models.JSONField(blank=True, default=list)),
                ("merged_pr_count", models.IntegerField(default=0)),
                ("merged_pr_refs", models.JSONField(blank=True, default=list)),
            ],
            options={
                "db_table": "teatree_external_outcome_snapshot",
                "ordering": ["-generated_at"],
                "indexes": [models.Index(fields=["overlay", "generated_at"], name="eos_overlay_generated_idx")],
            },
        ),
        migrations.CreateModel(
            name="FactoryScoreSnapshot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("window_days", models.IntegerField(default=0)),
                ("recipe_sha", models.CharField(max_length=64)),
                ("tree_sha", models.CharField(blank=True, default="", max_length=64)),
                ("aggregate", models.FloatField(blank=True, default=None, null=True)),
                ("verdict", models.CharField(max_length=16)),
                ("coverage", models.FloatField(default=0.0)),
                ("coverage_floor", models.FloatField(default=0.0)),
                ("recipe_approved", models.BooleanField(default=False)),
                ("signals", models.JSONField(blank=True, default=list)),
                ("delta_vs_previous", models.FloatField(blank=True, default=None, null=True)),
                ("delta_vs_last_different_recipe_sha", models.FloatField(blank=True, default=None, null=True)),
            ],
            options={
                "db_table": "teatree_factory_score_snapshot",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(fields=["overlay", "created_at"], name="fss_overlay_created_idx"),
                    models.Index(fields=["recipe_sha", "created_at"], name="fss_recipe_created_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="ForgeIngestCounter",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("window_start", models.DateTimeField()),
                ("kind", models.CharField(max_length=64)),
                ("count", models.PositiveBigIntegerField(default=0)),
            ],
            options={
                "verbose_name_plural": "forge ingest counters",
                "db_table": "teatree_forge_ingest_counter",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("window_start", "kind"), name="uniq_forge_ingest_counter_window_kind"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="GitHubAppInstallation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("app_id", models.BigIntegerField()),
                ("installation_id", models.BigIntegerField(unique=True)),
                ("account_login", models.CharField(blank=True, max_length=255)),
                ("suspended_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "verbose_name_plural": "GitHub App installations",
                "db_table": "teatree_github_app_installation",
                "indexes": [models.Index(fields=["app_id"], name="teatree_git_app_id_ebfb86_idx")],
            },
        ),
        migrations.CreateModel(
            name="HeadCarryOver",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("slug", models.CharField(max_length=255)),
                ("pr_id", models.IntegerField()),
                ("from_head", models.CharField(max_length=64)),
                ("to_head", models.CharField(max_length=64)),
                ("outcome", models.CharField(choices=[("carried", "Carried"), ("refused", "Refused")], max_length=8)),
                ("reason", models.CharField(blank=True, default="", max_length=32)),
                ("patch_id", models.CharField(blank=True, default="", max_length=64)),
                ("carried", models.JSONField(blank=True, default=dict)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_head_carry_over",
                "ordering": ["-recorded_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("slug", "pr_id", "to_head"), name="uniq_head_carry_over_slug_pr_head"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="HonestyEscalation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("session_id", models.CharField(max_length=255)),
                ("task_id", models.IntegerField(blank=True, null=True)),
                (
                    "reason",
                    models.CharField(
                        choices=[
                            ("user_asked", "User explicitly asked for honesty"),
                            ("self_assessed_dishonest", "Agent judges it was dishonest"),
                            ("accused_of_lying", "User accused the agent of lying"),
                            ("shipped_incomplete", "Shipped a job not verified complete"),
                        ],
                        max_length=32,
                    ),
                ),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("expires_at", models.DateTimeField()),
                ("cleared_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_honesty_escalation",
                "ordering": ["created_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("session_id", "task_id", "reason"), name="uniq_honestyescalation_session_task_reason"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="IncomingEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("slack", "Slack"),
                            ("gitlab", "GitLab"),
                            ("github", "GitHub"),
                            ("notion", "Notion"),
                            ("ci", "CI"),
                        ],
                        max_length=16,
                    ),
                ),
                ("event_name", models.CharField(blank=True, max_length=64)),
                ("signer", models.CharField(blank=True, max_length=64)),
                (
                    "origin",
                    models.CharField(
                        blank=True,
                        choices=[("webhook", "Webhook"), ("relay", "Relay"), ("poll", "Poll")],
                        max_length=16,
                    ),
                ),
                ("repo_key", models.CharField(blank=True, max_length=64)),
                ("action", models.CharField(blank=True, max_length=64)),
                ("occurred_at", models.DateTimeField(blank=True, null=True)),
                ("occurred_at_unknown", models.BooleanField(default=False)),
                ("actor", models.CharField(blank=True, max_length=255)),
                ("channel_ref", models.CharField(blank=True, max_length=255)),
                ("thread_ref", models.CharField(blank=True, max_length=255)),
                ("parent_ts", models.CharField(blank=True, max_length=255)),
                ("parent_text", models.TextField(blank=True)),
                ("body", models.TextField(blank=True)),
                ("payload_json", models.JSONField(blank=True, default=dict)),
                ("provenance", models.CharField(default="public", max_length=32)),
                ("received_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("processed_at", models.DateTimeField(blank=True, null=True)),
                ("idempotency_key", models.CharField(max_length=255, unique=True)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("last_error", models.TextField(blank=True)),
                ("next_retry_at", models.DateTimeField(blank=True, null=True)),
                ("dead_lettered_at", models.DateTimeField(blank=True, null=True)),
                (
                    "outcome",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("handled", "Handled"),
                            ("no_handler", "No handler"),
                            ("superseded", "Superseded"),
                            ("not_admitted", "Not admitted"),
                            ("replayed", "Replayed"),
                        ],
                        max_length=16,
                    ),
                ),
                ("reacted", models.JSONField(blank=True, default=list)),
            ],
            options={
                "db_table": "teatree_incoming_event",
                "ordering": ["-received_at"],
                "indexes": [
                    models.Index(fields=["source", "received_at"], name="teatree_inc_source_203a1a_idx"),
                    models.Index(
                        fields=["source", "repo_key", "event_name", "origin", "received_at"],
                        name="teatree_inc_source_08a214_idx",
                    ),
                    models.Index(fields=["processed_at"], name="teatree_inc_process_8931a8_idx"),
                    models.Index(fields=["dead_lettered_at"], name="teatree_inc_dead_le_72e0f8_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="InstructionComplianceRecord",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "rule_source",
                    models.CharField(
                        choices=[
                            ("memory", "Durable memory"),
                            ("skill", "Loaded-skill rule"),
                            ("claude_md", "CLAUDE.md clause"),
                            ("gate", "System gate"),
                            ("in_session", "Explicit in-session user directive"),
                        ],
                        max_length=16,
                    ),
                ),
                ("rule_identity", models.CharField(max_length=512)),
                ("evidence", models.TextField(blank=True, default="")),
                ("is_recurrence", models.BooleanField(default=False)),
                (
                    "remediation",
                    models.CharField(
                        choices=[
                            ("none", "Not yet remediated"),
                            ("memory", "Wrote another memory (forbidden for a recurrence)"),
                            ("escalation", "Filed a gate/eval enforcement ticket"),
                        ],
                        default="none",
                        max_length=16,
                    ),
                ),
                ("escalation_url", models.CharField(blank=True, default="", max_length=512)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "snapshot",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="records",
                        to="core.instructioncompliancesnapshot",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_instruction_compliance_record",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="InteractiveDispatch",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("session_id", models.CharField(blank=True, default="", max_length=200)),
                ("agent_id", models.CharField(blank=True, default="", max_length=200)),
                ("admitted_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("released_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "verbose_name_plural": "interactive dispatches",
                "db_table": "teatree_interactive_dispatch",
                "ordering": ["admitted_at"],
                "indexes": [models.Index(fields=["released_at", "admitted_at"], name="idx_dispatch_seat_live")],
            },
        ),
        migrations.CreateModel(
            name="McpCallAudit",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("caller_key", models.CharField(max_length=255)),
                ("caller_source", models.CharField(max_length=32)),
                ("tool", models.CharField(max_length=128)),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("ok", "Ran"),
                            ("refused", "Refused by the access check"),
                            ("failed", "The tool failed"),
                        ],
                        max_length=16,
                    ),
                ),
                ("detail", models.TextField(blank=True)),
                ("arguments", models.TextField(blank=True)),
                ("duration_ms", models.PositiveIntegerField(default=0)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_mcp_call_audit",
                "ordering": ["-created_at"],
                "indexes": [models.Index(fields=["caller_key", "created_at"], name="teatree_mcp_caller__2bd419_idx")],
            },
        ),
        migrations.CreateModel(
            name="MergeableNotified",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("slug", models.CharField(max_length=255)),
                ("pr_id", models.IntegerField()),
                ("head_sha", models.CharField(max_length=64)),
                ("pr_url", models.URLField(blank=True, default="", max_length=512)),
                ("notified_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_mergeable_notified",
                "ordering": ["-notified_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("slug", "pr_id", "head_sha"), name="uniq_mergeable_notified_slug_pr_head"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ModeScheduleSlot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("days", models.JSONField()),
                ("start_time", models.TimeField()),
                ("preset_name", models.CharField(max_length=64)),
                (
                    "schedule",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="slots", to="core.modeschedule"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_loop_schedule_slot",
                "ordering": ["start_time"],
            },
        ),
        migrations.CreateModel(
            name="MRReviewLock",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("slug", models.CharField(max_length=255)),
                ("pr_id", models.IntegerField()),
                ("mr_url", models.URLField(blank=True, default="", max_length=512)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("idle", "Idle"),
                            ("review_dispatched", "Review dispatched"),
                            ("resolved", "Resolved"),
                        ],
                        default="idle",
                        max_length=32,
                    ),
                ),
                ("holder", models.CharField(blank=True, default="", max_length=255)),
                ("dispatched_at", models.DateTimeField(blank=True, null=True)),
                ("deadline", models.DateTimeField(blank=True, null=True)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_mr_review_lock",
                "constraints": [models.UniqueConstraint(fields=("slug", "pr_id"), name="uniq_mrreviewlock_slug_pr")],
            },
        ),
        migrations.CreateModel(
            name="OnBehalfAudit",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("person", models.CharField(blank=True, db_index=True, default="", max_length=180)),
                ("target", models.CharField(max_length=512)),
                ("action", models.CharField(max_length=64)),
                ("approver_id", models.CharField(max_length=255)),
                ("executed_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "approval",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="audits", to="core.onbehalfapproval"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_on_behalf_audit",
                "ordering": ["-executed_at"],
            },
        ),
        migrations.CreateModel(
            name="OutboundClaim",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("agent_session_id", models.CharField(blank=True, max_length=255)),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("slack_dm", "Slack DM"),
                            ("slack_reaction", "Slack reaction"),
                            ("gitlab_note", "GitLab note"),
                            ("gitlab_approve", "GitLab approve"),
                            ("notion_comment", "Notion comment"),
                            ("notion_edit", "Notion edit"),
                        ],
                        max_length=32,
                    ),
                ),
                ("target_url", models.URLField(blank=True, max_length=1024)),
                ("idempotency_key", models.CharField(max_length=255, unique=True)),
                ("claim_ts", models.DateTimeField(default=django.utils.timezone.now)),
                ("verified_at", models.DateTimeField(blank=True, null=True)),
                ("drift_detected", models.BooleanField(default=False)),
                ("drift_reason", models.TextField(blank=True)),
                ("drift_alerted_at", models.DateTimeField(blank=True, null=True)),
                ("extra", models.JSONField(blank=True, default=dict)),
                ("undone_at", models.DateTimeField(blank=True, null=True)),
                ("undone_by", models.CharField(blank=True, max_length=128)),
            ],
            options={
                "db_table": "teatree_outbound_claim",
                "ordering": ["-claim_ts"],
                "indexes": [
                    models.Index(fields=["kind", "claim_ts"], name="teatree_out_kind_5e3ffc_idx"),
                    models.Index(fields=["verified_at", "drift_detected"], name="teatree_out_verifie_95715a_idx"),
                    models.Index(fields=["drift_detected", "drift_alerted_at"], name="teatree_out_drift_d_1de770_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="MergeClear",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("pr_id", models.IntegerField()),
                ("slug", models.CharField(max_length=255)),
                ("host_kind", models.CharField(blank=True, default="", max_length=16)),
                ("reviewed_sha", models.CharField(max_length=64)),
                ("hold_disposition_ids", models.JSONField(blank=True, default=list)),
                ("reviewer_identity", models.CharField(max_length=255)),
                (
                    "gh_verify_result",
                    models.CharField(
                        choices=[("green", "Green"), ("pending", "Pending"), ("failed", "Failed")], max_length=32
                    ),
                ),
                (
                    "blast_class",
                    models.CharField(
                        choices=[
                            ("substrate", "Substrate (healing/gate substrate)"),
                            ("logic", "Logic (non-substrate business logic)"),
                            ("docs", "Docs (documentation/spec only)"),
                        ],
                        max_length=16,
                    ),
                ),
                ("human_authorizer", models.CharField(blank=True, default="", max_length=255)),
                (
                    "actor_kind",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("owner", "Owner"),
                            ("factory_loop", "Factory loop"),
                            ("hand_session", "Hand session"),
                        ],
                        default="",
                        max_length=32,
                    ),
                ),
                ("delegation", models.CharField(blank=True, default="", max_length=255)),
                ("merge_forge_account", models.CharField(blank=True, default="", max_length=255)),
                ("expedite_authorizer", models.CharField(blank=True, default="", max_length=255)),
                ("local_ci_green_sha", models.CharField(blank=True, default="", max_length=64)),
                ("issued_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("consumed_at", models.DateTimeField(blank=True, null=True)),
                ("merged_without_squash", models.BooleanField(default=False)),
                (
                    "owner_grant",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="merge_clears",
                        to="core.ownergrant",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_merge_clear",
                "ordering": ["-issued_at"],
            },
        ),
        migrations.CreateModel(
            name="MergeAudit",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("person", models.CharField(blank=True, db_index=True, default="", max_length=180)),
                ("merged_sha", models.CharField(max_length=64)),
                ("merged_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("required_checks_status", models.CharField(max_length=32)),
                ("forge_account", models.CharField(blank=True, default="", max_length=255)),
                ("repo_slug", models.CharField(blank=True, default="", max_length=255)),
                ("expedited_by", models.CharField(blank=True, default="", max_length=255)),
                ("standing_delegation_by", models.CharField(blank=True, default="", max_length=255)),
                (
                    "clear",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="audits", to="core.mergeclear"
                    ),
                ),
                (
                    "owner_grant",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="merge_audits",
                        to="core.ownergrant",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_merge_audit",
                "ordering": ["-merged_at"],
            },
        ),
        migrations.CreateModel(
            name="OwnerGrantUse",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("gate", models.CharField(max_length=80)),
                ("actor", models.CharField(max_length=255)),
                ("subject", models.CharField(blank=True, max_length=1024)),
                ("verified", models.BooleanField()),
                ("used_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "grant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name="uses", to="core.ownergrant"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_owner_grant_use",
                "ordering": ["-used_at", "-pk"],
            },
        ),
        migrations.CreateModel(
            name="PendingPullRequest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("repo_path", models.CharField(max_length=1024)),
                ("branch", models.CharField(max_length=255)),
                ("reason", models.CharField(blank=True, default="", max_length=255)),
                ("spec", models.JSONField(blank=True, default=dict)),
                ("deferred_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("drain_attempts", models.PositiveIntegerField(default=0)),
                ("last_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("last_error", models.TextField(blank=True, default="")),
            ],
            options={
                "db_table": "teatree_pending_pull_request",
                "ordering": ["-deferred_at"],
                "constraints": [
                    models.UniqueConstraint(fields=("repo_path", "branch"), name="uniq_pending_pr_repo_branch")
                ],
            },
        ),
        migrations.CreateModel(
            name="Publication",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("key", models.CharField(max_length=128, unique=True)),
                ("destination_kind", models.CharField(max_length=32)),
                ("destination", models.CharField(max_length=128)),
                ("window_start", models.DateTimeField()),
                ("window_end", models.DateTimeField()),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("drafting", "Drafting"),
                            ("carded", "Carded"),
                            ("posted", "Posted"),
                            ("failed", "Failed"),
                        ],
                        default="drafting",
                        max_length=16,
                    ),
                ),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("facts", models.JSONField(blank=True, default=dict)),
                ("text", models.TextField(blank=True, default="")),
                ("text_sha256", models.CharField(blank=True, default="", max_length=64)),
                ("posted_channel", models.CharField(blank=True, default="", max_length=64)),
                ("posted_ts", models.CharField(blank=True, default="", max_length=32)),
                ("permalink", models.URLField(blank=True, default="", max_length=512)),
                ("posted_at", models.DateTimeField(blank=True, null=True)),
                ("read_back_sha256", models.CharField(blank=True, default="", max_length=64)),
                ("verified_at", models.DateTimeField(blank=True, null=True)),
                ("last_error", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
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
            ],
            options={
                "db_table": "teatree_publication",
            },
        ),
        migrations.CreateModel(
            name="RedCardSignal",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("channel", models.CharField(max_length=64)),
                ("slack_ts", models.CharField(max_length=64)),
                (
                    "signal_kind",
                    models.CharField(
                        choices=[
                            ("red_circle", "Red Circle reaction"),
                            ("no_entry_sign", "No Entry Sign reaction"),
                            ("red_card_text", "Literal 'RED CARD' text"),
                        ],
                        max_length=32,
                    ),
                ),
                ("user_id", models.CharField(max_length=64)),
                ("offending_message_ts", models.CharField(blank=True, default="", max_length=64)),
                ("offending_message_text", models.TextField(blank=True, default="")),
                ("signal_text", models.TextField(blank=True, default="")),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("eyes_added", "Eyes Added"),
                            ("issue_filed", "Issue Filed"),
                            ("resolved", "Resolved"),
                        ],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("observed_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("eyes_reacted_at", models.DateTimeField(blank=True, null=True)),
                ("filed_issue_url", models.URLField(blank=True, default="", max_length=500)),
                ("issue_filed_at", models.DateTimeField(blank=True, null=True)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_red_card_signal",
                "ordering": ["observed_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("overlay", "channel", "slack_ts"), name="uniq_redcardsignal_overlay_channel_ts"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="RedMrFixAttempt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("pr_url", models.URLField(max_length=512)),
                ("head_sha", models.CharField(max_length=82)),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("ci_red", "CI red"),
                            ("merge_conflict", "Merge conflict"),
                            ("review_findings", "Review findings"),
                        ],
                        default="ci_red",
                        max_length=32,
                    ),
                ),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("dispatched_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("worktree_hint", models.CharField(blank=True, default="", max_length=512)),
            ],
            options={
                "db_table": "teatree_red_mr_fix_attempt",
                "ordering": ["-dispatched_at"],
                "constraints": [
                    models.UniqueConstraint(fields=("pr_url", "head_sha", "kind"), name="uniq_redmrfix_url_sha_kind")
                ],
            },
        ),
        migrations.CreateModel(
            name="ReplayCursor",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("project", models.CharField(max_length=255)),
                ("family", models.CharField(max_length=32)),
                ("read_until", models.DateTimeField()),
            ],
            options={
                "db_table": "teatree_replay_cursor",
                "constraints": [models.UniqueConstraint(fields=("project", "family"), name="uniq_replay_cursor")],
            },
        ),
        migrations.CreateModel(
            name="ReviewAssignment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("mr_url", models.URLField(max_length=500)),
                ("user_id", models.CharField(max_length=64)),
                ("channel", models.CharField(max_length=64)),
                ("slack_ts", models.CharField(max_length=64)),
                (
                    "state",
                    models.CharField(
                        choices=[("pending", "Pending"), ("approved", "Approved")], default="pending", max_length=16
                    ),
                ),
                ("trigger", models.CharField(default="", max_length=16)),
                ("observed_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("approved_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_review_assignment",
                "ordering": ["observed_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("overlay", "mr_url", "user_id"), name="uniq_reviewassignment_overlay_mr_user"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ReviewRequestPost",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("mr_url", models.URLField(max_length=512, unique=True)),
                ("overlay", models.CharField(blank=True, db_index=True, max_length=255, null=True)),
                ("slack_channel_id", models.CharField(max_length=64)),
                ("slack_thread_ts", models.CharField(max_length=64)),
                ("bot_id", models.CharField(blank=True, max_length=64)),
                ("last_nag_at", models.DateTimeField(blank=True, null=True)),
                ("last_nag_reply_ts", models.CharField(blank=True, max_length=64)),
                ("nag_count", models.PositiveIntegerField(default=0)),
                ("resumed_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("done_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_review_request_post",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(fields=["created_at"], name="teatree_rev_created_579285_idx"),
                    models.Index(fields=["done_at"], name="teatree_rev_done_at_59cc46_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="ScannedBroadcast",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("channel", models.CharField(max_length=64)),
                ("slack_ts", models.CharField(max_length=64)),
                ("mr_urls", models.JSONField(default=list)),
                (
                    "classification",
                    models.CharField(
                        choices=[("all_merged", "All Merged"), ("pending", "Pending"), ("taken", "Taken")],
                        max_length=16,
                    ),
                ),
                ("reviewer_task_id", models.CharField(blank=True, default="", max_length=64)),
                ("observed_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("reclassified_at", models.DateTimeField(blank=True, null=True)),
                ("manually_classified", models.BooleanField(default=False)),
                ("manually_classified_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_scanned_broadcast",
                "ordering": ["observed_at"],
                "constraints": [
                    models.UniqueConstraint(fields=("channel", "slack_ts"), name="uniq_scannedbroadcast_channel_ts")
                ],
            },
        ),
        migrations.CreateModel(
            name="SecretCutover",
            fields=[
                ("id", models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False)),
                ("applied_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "teatree_secret_cutover",
                "constraints": [models.CheckConstraint(condition=models.Q(("id", 1)), name="secret_cutover_singleton")],
            },
        ),
        migrations.CreateModel(
            name="SelfPrReviewClaim",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("pr_id", models.IntegerField()),
                ("head_sha", models.CharField(max_length=64)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("dispatched", "Dispatched"),
                            ("unverified", "Unverified"),
                            ("resolved", "Resolved"),
                            ("refused", "Refused"),
                        ],
                        default="dispatched",
                        max_length=32,
                    ),
                ),
                ("deadline", models.DateTimeField(blank=True, null=True)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=1)),
                ("dispatched_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("slug", models.CharField(max_length=128)),
                ("variant", models.CharField(blank=True, default="", max_length=64)),
            ],
            options={
                "db_table": "teatree_codex_review_marker",
                "ordering": ["-dispatched_at"],
                "abstract": False,
                "constraints": [
                    models.UniqueConstraint(
                        fields=("slug", "pr_id", "head_sha"), name="uniq_codexreviewmarker_slug_pr_sha"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="SendAudit",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "channel",
                    models.CharField(
                        choices=[("slack", "Slack"), ("github", "GitHub"), ("gitlab", "GitLab"), ("other", "Other")],
                        max_length=16,
                    ),
                ),
                ("destination", models.CharField(blank=True, max_length=512)),
                ("action", models.CharField(blank=True, max_length=64)),
                ("target", models.CharField(blank=True, max_length=512)),
                ("overlay", models.CharField(blank=True, max_length=255)),
                (
                    "allowlist_verdict",
                    models.CharField(
                        choices=[
                            ("allowed", "Allowed"),
                            ("warned", "Warned (audit-only, not blocked)"),
                            ("denied", "Denied (enforce-mode block)"),
                        ],
                        max_length=16,
                    ),
                ),
                ("redaction_applied", models.BooleanField(default=False)),
                ("redaction_matches", models.JSONField(blank=True, default=list)),
                ("provenance", models.CharField(blank=True, max_length=32)),
                ("authorized_by", models.CharField(blank=True, max_length=255)),
                ("agent_session_id", models.CharField(blank=True, max_length=255)),
                ("payload_summary", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_send_audit",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(fields=["channel", "destination"], name="teatree_sen_channel_3db874_idx"),
                    models.Index(fields=["overlay", "created_at"], name="teatree_sen_overlay_4b1a2d_idx"),
                ],
            },
        ),
        migrations.AddField(
            model_name="deferredquestion",
            name="task_session",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to="core.session"
            ),
        ),
        migrations.CreateModel(
            name="SessionHandover",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("from_session", models.CharField(max_length=255)),
                ("to_session", models.CharField(blank=True, default="", max_length=255)),
                ("payload", models.TextField()),
                ("subagent_wrapup", models.JSONField(blank=True, default=list)),
                ("last_barrier_at", models.DateTimeField(blank=True, null=True)),
                ("barrier_ran_at_latest_handoff", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("claimed_at", models.DateTimeField(blank=True, null=True)),
                ("claimed_by", models.CharField(blank=True, default="", max_length=255)),
            ],
            options={
                "db_table": "teatree_session_handover",
                "indexes": [models.Index(fields=["to_session", "claimed_at"], name="teatree_ses_to_sess_aafffd_idx")],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("claimed_at__isnull", True)),
                        fields=("from_session",),
                        name="uniq_unclaimed_handover_per_from_session",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("claimed_at__isnull", False),
                            ("to_session", ""),
                            models.Q(("to_session", models.F("from_session")), _negated=True),
                            _connector="OR",
                        ),
                        name="ck_handover_target_not_self",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("claimed_at__isnull", False),
                            models.Q(("to_session", "loop-runner"), _negated=True),
                            _connector="OR",
                        ),
                        name="ck_handover_target_not_loop_runner",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="SessionTodo",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("text", models.TextField()),
                (
                    "status",
                    models.CharField(
                        choices=[("pending", "Pending"), ("in_progress", "In progress"), ("done", "Done")],
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("order", models.PositiveIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "session",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="todos", to="core.session"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_session_todo",
                "ordering": ["order", "pk"],
            },
        ),
        migrations.CreateModel(
            name="SlackSelfAckReaction",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("channel", models.CharField(max_length=64)),
                ("item_ts", models.CharField(max_length=64)),
                ("reacted_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_slack_self_ack_reaction",
                "ordering": ["reacted_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("overlay", "channel", "item_ts"), name="uniq_selfack_overlay_channel_ts"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="SweepSkipStreak",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("slug", models.CharField(max_length=255)),
                ("pr_id", models.IntegerField()),
                ("reason", models.CharField(max_length=128)),
                ("url", models.URLField(blank=True, default="", max_length=512)),
                ("first_seen_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("last_seen_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("tick_count", models.PositiveIntegerField(default=1)),
                ("surfaced_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "teatree_sweep_skip_streak",
                "ordering": ["-last_seen_at"],
                "constraints": [
                    models.UniqueConstraint(fields=("slug", "pr_id"), name="uniq_sweep_skip_streak_slug_pr")
                ],
            },
        ),
        migrations.CreateModel(
            name="Task",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("subject", models.CharField(blank=True, max_length=120)),
                ("created_at", models.DateTimeField(auto_now_add=True, null=True)),
                ("phase", models.CharField(blank=True, max_length=64)),
                ("execution_reason", models.TextField(blank=True)),
                ("input_key", models.CharField(blank=True, db_default="", db_index=True, default="", max_length=64)),
                (
                    "session_continuation",
                    models.CharField(
                        choices=[("fresh", "Fresh"), ("parent", "Resume parent"), ("self", "Resume self")],
                        db_default="fresh",
                        default="fresh",
                        max_length=8,
                    ),
                ),
                ("failure_reason", models.TextField(blank=True, default="")),
                (
                    "failure_kind",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("unrecorded", "No reason recorded"),
                            ("unclassified", "Unclassified"),
                            ("lease_lost", "Lease lost to another worker"),
                            ("lease_expired", "Lease expired and was reaped"),
                            ("runtime_ceiling", "Runtime ceiling exceeded"),
                            ("usage_limit_parked", "Halted on a usage window"),
                            ("no_sandbox_slot", "Waiting for a sandbox slot"),
                            ("checkpoint_interrupted", "Interrupted for a deploy checkpoint"),
                            ("credential_exhausted", "Credentials exhausted"),
                            ("credential_missing", "No credential configured"),
                            ("harness_config_invalid", "Invalid harness configuration"),
                            ("overlay_unknown", "Overlay not installed or misnamed"),
                            ("harness_crash", "Harness crashed"),
                            ("harness_control_timeout", "Harness control request timed out"),
                            ("outage", "Network or API outage"),
                            ("result_error", "Run ended without a clean result"),
                            ("resume_refused", "Resume ended without taking a turn"),
                            ("result_schema_invalid", "Result envelope violated the schema"),
                            ("provision_failed", "Worktree provisioning failed"),
                            ("landing_unverified", "Work never landed"),
                            ("no_result_envelope", "No result envelope produced"),
                            ("evidence_missing", "Required evidence missing"),
                            ("recording_refused", "Recording refused by a gate"),
                            ("venue_limit", "Reviewer venue could not read the evidence"),
                            ("plan_missing", "No plan recorded before an implementing dispatch"),
                            ("review_unrecordable", "Review verdict could not be recorded"),
                            ("issue_closed", "Issue already closed on the forge"),
                            ("cancelled", "Cancelled by an operator"),
                            ("superseded", "Superseded by rework"),
                            ("agent_abandoned", "Agent failed the task without a reason"),
                            ("head_superseded", "PR head advanced past the reviewed tree"),
                            ("cli_too_old_for_model", "Claude Code too old for the configured model"),
                            ("plan_stale", "Plan not current at the CODED transition"),
                            ("database_locked", "Control database was locked past the wait"),
                            ("context_exhausted", "Context window exhausted"),
                            ("capability_missing", "No identity may perform the action"),
                            ("harness_refused", "Harness refused the dispatch before any side effect"),
                            ("interrupted", "Run interrupted from outside"),
                            ("test_login_refused", "The target refused the login"),
                            ("admission_held", "Waiting for admission"),
                            ("checkout_parked", "Waiting for its checkout"),
                            ("operator_paused", "Paused by an operator"),
                            ("review_held", "Review held until the checkout and the forge agree on the head"),
                            ("window_held", "Held until the target's open window"),
                        ],
                        default="",
                        max_length=32,
                    ),
                ),
                (
                    "status",
                    django_fsm.FSMField(
                        choices=[
                            ("pending", "Pending"),
                            ("claimed", "Claimed"),
                            ("completed", "Completed"),
                            ("failed", "Failed"),
                        ],
                        default="pending",
                        max_length=32,
                    ),
                ),
                ("claimed_at", models.DateTimeField(blank=True, null=True)),
                ("claimed_by", models.CharField(blank=True, max_length=255)),
                ("claimed_by_session", models.CharField(blank=True, default="", max_length=255)),
                ("claimed_generation", models.CharField(blank=True, db_default="", default="", max_length=40)),
                ("lease_expires_at", models.DateTimeField(blank=True, null=True)),
                ("heartbeat_at", models.DateTimeField(blank=True, null=True)),
                ("owner_pid", models.PositiveIntegerField(blank=True, null=True)),
                ("owner_pid_namespace", models.CharField(blank=True, db_default="", default="", max_length=64)),
                ("owner_driving_since", models.DateTimeField(blank=True, null=True)),
                ("not_before", models.DateTimeField(blank=True, null=True)),
                ("admitted_at", models.DateTimeField(blank=True, null=True)),
                ("result_artifact_path", models.CharField(blank=True, max_length=500)),
                ("reclaim_count", models.PositiveIntegerField(default=0)),
                ("last_sweep_check_ts", models.DateTimeField(blank=True, null=True)),
                ("slack_origin", models.JSONField(blank=True, db_default={}, default=dict)),
                (
                    "parent_task",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="child_tasks",
                        to="core.task",
                    ),
                ),
                (
                    "session",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="tasks", to="core.session"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_task",
            },
        ),
        migrations.CreateModel(
            name="LiveControlCommand",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("target_task_pk", models.PositiveBigIntegerField()),
                ("verb", models.CharField(max_length=20)),
                ("text", models.TextField(blank=True, default="")),
                ("command_id", models.CharField(blank=True, default="", max_length=128)),
                ("outcome", models.CharField(blank=True, default="", max_length=40)),
                ("code", models.CharField(blank=True, default="", max_length=40)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "issued_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="issued_live_controls", to="core.task"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_live_control_command",
            },
        ),
        migrations.AddField(
            model_name="deferredquestion",
            name="parked_task",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="deferred_questions",
                to="core.task",
            ),
        ),
        migrations.CreateModel(
            name="Ticket",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("requested_by", models.CharField(blank=True, db_index=True, default="", max_length=180)),
                ("overlay", models.CharField(max_length=255)),
                ("issue_url", models.URLField(blank=True, max_length=500)),
                ("variant", models.CharField(blank=True, max_length=100)),
                ("repos", models.JSONField(blank=True, default=list)),
                (
                    "state",
                    django_fsm.FSMField(
                        choices=[
                            ("not_started", "Not started"),
                            ("scoped", "Scoped"),
                            ("work_started", "Work started"),
                            ("plan_recorded", "Plan recorded"),
                            ("coded", "Coded"),
                            ("tested", "Tested"),
                            ("self_reviewed", "Self-reviewed"),
                            ("pr_opened", "PR opened"),
                            ("review_requested", "In peer review"),
                            ("merged", "Merged"),
                            ("retro_recorded", "Retro recorded"),
                            ("delivered", "Delivered"),
                            ("review_delivered", "Review delivered"),
                            ("ignored", "Ignored"),
                        ],
                        default="not_started",
                        max_length=32,
                    ),
                ),
                (
                    "role",
                    models.CharField(
                        choices=[("author", "Author"), ("reviewer", "Reviewer")], default="author", max_length=16
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[("feature", "Feature"), ("fix", "Fix")], default="feature", max_length=16
                    ),
                ),
                ("extra", models.JSONField(blank=True, default=dict)),
                ("context", models.TextField(blank=True, default="")),
                ("short_description", models.CharField(blank=True, default="", max_length=80)),
                ("acting_admin", models.CharField(blank=True, default="", max_length=180)),
                ("remote_missing", models.BooleanField(default=False)),
                ("expedited", models.BooleanField(default=False)),
                ("repo_namespaced_key", models.CharField(blank=True, db_index=True, default="", max_length=300)),
                ("issue_number", models.CharField(blank=True, db_index=True, default="", max_length=32)),
            ],
            options={
                "db_table": "teatree_ticket",
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("issue_url", ""), _negated=True),
                        fields=("issue_url",),
                        name="unique_nonempty_issue_url",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("repo_namespaced_key", ""), _negated=True),
                        fields=("repo_namespaced_key",),
                        name="unique_nonempty_repo_namespaced_key",
                    ),
                ],
            },
        ),
        migrations.AddField(
            model_name="task",
            name="ticket",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE, related_name="tasks", to="core.ticket"
            ),
        ),
        migrations.CreateModel(
            name="SessionCommand",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("command_id", models.CharField(max_length=128, unique=True)),
                ("text", models.TextField()),
                ("answer_channel", models.CharField(blank=True, default="", max_length=64)),
                ("answer_thread_ts", models.CharField(blank=True, default="", max_length=64)),
                ("outcome", models.CharField(blank=True, default="", max_length=40)),
                ("code", models.CharField(blank=True, default="", max_length=40)),
                ("accepted_at", models.CharField(blank=True, default="", max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("turn_ended_at", models.DateTimeField(blank=True, null=True)),
                (
                    "answer_fate",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("posted", "Posted"),
                            ("carded", "Carded"),
                            ("no_thread", "No Thread"),
                            ("no_answer", "No Answer"),
                            ("unreadable", "Unreadable"),
                            ("stopped", "Stopped"),
                            ("lost", "Lost"),
                        ],
                        default="",
                        max_length=16,
                    ),
                ),
                ("replayed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "task",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="session_commands", to="core.task"
                    ),
                ),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="session_commands", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_session_command",
            },
        ),
        migrations.AddField(
            model_name="session",
            name="ticket",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE, related_name="sessions", to="core.ticket"
            ),
        ),
        migrations.CreateModel(
            name="Rubric",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="rubrics", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_rubric",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="RoundMetric",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(choices=[("review", "Review")], max_length=24)),
                ("subject", models.CharField(max_length=64)),
                ("round_number", models.PositiveIntegerField()),
                ("size", models.PositiveIntegerField(default=0)),
                ("outcome", models.CharField(blank=True, default="", max_length=32)),
                ("detail", models.JSONField(default=dict)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="round_metrics", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_round_metric",
            },
        ),
        migrations.CreateModel(
            name="ReviewVerdict",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("pr_id", models.IntegerField()),
                ("slug", models.CharField(max_length=255)),
                ("reviewed_sha", models.CharField(max_length=64)),
                (
                    "verdict",
                    models.CharField(
                        choices=[("merge_safe", "Merge-safe"), ("hold", "Hold"), ("unverified", "Unverified")],
                        max_length=16,
                    ),
                ),
                ("reviewer_identity", models.CharField(max_length=255)),
                (
                    "reviewer_identity_normalized",
                    models.CharField(blank=True, db_index=True, default="", max_length=255),
                ),
                (
                    "blast_class",
                    models.CharField(
                        choices=[
                            ("substrate", "Substrate (healing/gate substrate)"),
                            ("logic", "Logic (non-substrate business logic)"),
                            ("docs", "Docs (documentation/spec only)"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "gh_verify_result",
                    models.CharField(
                        choices=[("green", "Green"), ("pending", "Pending"), ("failed", "Failed")], max_length=32
                    ),
                ),
                ("findings", models.JSONField(blank=True, default=list)),
                ("evidence_gaps", models.JSONField(blank=True, db_default=[], default=list)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ticket",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="review_verdicts",
                        to="core.ticket",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_review_verdict",
                "ordering": ["-recorded_at"],
            },
        ),
        migrations.CreateModel(
            name="ReviewEvidence",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "kind",
                    models.CharField(
                        choices=[("cold_review", "Cold review"), ("integration_review", "Integration review")],
                        max_length=32,
                    ),
                ),
                ("reviewer_identity", models.CharField(max_length=255)),
                ("verdict", models.CharField(max_length=32)),
                ("head_sha", models.CharField(max_length=64)),
                ("repos", models.JSONField(blank=True, default=list)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="review_evidences", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_review_evidence",
                "ordering": ["-recorded_at"],
            },
        ),
        migrations.CreateModel(
            name="PullRequest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, max_length=255)),
                ("url", models.URLField(max_length=500)),
                ("repo", models.CharField(max_length=255)),
                ("iid", models.CharField(max_length=50)),
                ("slack_url", models.URLField(blank=True, max_length=500)),
                ("review_requested_at", models.DateTimeField(blank=True, null=True)),
                (
                    "state",
                    django_fsm.FSMField(
                        choices=[
                            ("open", "Open"),
                            ("review_requested", "Review requested"),
                            ("approved", "Approved"),
                            ("merged", "Merged"),
                            ("closed", "Closed"),
                        ],
                        default="open",
                        max_length=32,
                    ),
                ),
                (
                    "create_verification",
                    models.CharField(
                        choices=[("pending", "Pending"), ("confirmed", "Confirmed")], default="pending", max_length=16
                    ),
                ),
                ("create_verified_at", models.DateTimeField(blank=True, null=True)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="pull_requests", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_pull_request",
            },
        ),
        migrations.CreateModel(
            name="PlanArtifact",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("plan_text", models.TextField()),
                ("recorded_by", models.CharField(blank=True, default="", max_length=255)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("base_sha", models.CharField(blank=True, default="", max_length=64)),
                ("adequacy", models.JSONField(blank=True, default=dict)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="plan_artifacts", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_plan_artifact",
                "ordering": ["-recorded_at"],
            },
        ),
        migrations.CreateModel(
            name="MergeVoid",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("host_kind", models.CharField(max_length=16)),
                ("slug", models.CharField(max_length=255)),
                ("pr_id", models.PositiveIntegerField()),
                ("pr_url", models.URLField(max_length=500)),
                ("merged_sha", models.CharField(max_length=64)),
                ("content_head", models.CharField(max_length=64)),
                ("merge_base", models.CharField(max_length=64)),
                ("default_branch", models.CharField(max_length=255)),
                ("default_tip", models.CharField(max_length=64)),
                ("changed_paths", models.JSONField(default=list)),
                ("evidence", models.JSONField(default=dict)),
                ("reason", models.TextField()),
                ("actor", models.CharField(max_length=255)),
                ("voided_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("tickets", models.ManyToManyField(blank=True, related_name="merge_voids", to="core.ticket")),
            ],
            options={
                "db_table": "teatree_merge_void",
                "ordering": ["-voided_at"],
            },
        ),
        migrations.AddField(
            model_name="mergeclear",
            name="ticket",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="merge_clears",
                to="core.ticket",
            ),
        ),
        migrations.CreateModel(
            name="LandscapeArtifact",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("survey", models.JSONField(default=dict)),
                ("recorded_by", models.CharField(blank=True, default="", max_length=255)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="landscape_artifacts",
                        to="core.ticket",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_landscape_artifact",
                "ordering": ["-recorded_at"],
            },
        ),
        migrations.CreateModel(
            name="ImplementedIssueMarker",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("issue_url", models.URLField(max_length=512)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("dispatched", "Dispatched"),
                            ("ticket_created", "Ticket created"),
                            ("completed", "Completed"),
                            ("abandoned", "Abandoned"),
                            ("declined", "Declined by an operator"),
                        ],
                        default="dispatched",
                        max_length=16,
                    ),
                ),
                ("dispatched_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("head_sha", models.CharField(blank=True, default="", max_length=64)),
                ("claimed_by_instance", models.CharField(blank=True, default="", max_length=64)),
                ("claim_ref_sha", models.CharField(blank=True, default="", max_length=64)),
                ("claim_lineage", models.CharField(blank=True, db_default="", default="", max_length=32)),
                (
                    "ticket",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="implemented_issue_markers",
                        to="core.ticket",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_implemented_issue_marker",
                "ordering": ["-dispatched_at"],
            },
        ),
        migrations.CreateModel(
            name="EscalationRequest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("situation_kind", models.CharField(max_length=32)),
                ("dedupe_marker", models.CharField(db_index=True, max_length=64)),
                ("facts", models.JSONField(default=dict)),
                ("decision", models.CharField(max_length=32)),
                ("private_context", models.JSONField(blank=True, default=dict)),
                (
                    "status",
                    models.CharField(
                        choices=[("pending", "Pending"), ("recorded", "Recorded"), ("resolved", "Resolved")],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("last_error", models.TextField(blank=True, default="")),
                ("last_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                (
                    "task",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="core.task",
                    ),
                ),
                (
                    "ticket",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="escalation_requests",
                        to="core.ticket",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_escalation_request",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="E2eMandatoryRun",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("head_sha", models.CharField(max_length=64)),
                ("spec", models.CharField(max_length=512)),
                ("result", models.CharField(choices=[("green", "Green"), ("red", "Red")], max_length=16)),
                (
                    "target",
                    models.CharField(
                        choices=[
                            ("unknown", "Unknown"),
                            ("dev", "Dev"),
                            ("qa", "QA"),
                            ("local", "Local"),
                            ("stack", "Stack"),
                        ],
                        default="unknown",
                        max_length=16,
                    ),
                ),
                ("tenant", models.CharField(blank=True, default="", max_length=64)),
                ("posted_url", models.CharField(blank=True, default="", max_length=512)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="e2e_mandatory_runs", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_e2e_mandatory_run",
                "ordering": ["-recorded_at"],
            },
        ),
        migrations.CreateModel(
            name="E2EBypassAudit",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("head_sha", models.CharField(max_length=64)),
                ("approver_id", models.CharField(max_length=255)),
                ("executed_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "approval",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="audits", to="core.e2ebypassapproval"
                    ),
                ),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="e2e_bypass_audits", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_e2e_bypass_audit",
                "ordering": ["-executed_at"],
            },
        ),
        migrations.AddField(
            model_name="e2ebypassapproval",
            name="ticket",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE, related_name="e2e_bypass_approvals", to="core.ticket"
            ),
        ),
        migrations.CreateModel(
            name="Directive",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("raw_text", models.TextField()),
                (
                    "source",
                    models.CharField(
                        choices=[("cli", "CLI"), ("incoming_event", "Incoming event"), ("dream_ask", "Dream ask")],
                        max_length=32,
                    ),
                ),
                ("scope_overlay", models.CharField(blank=True, default="", max_length=64)),
                ("taint", models.CharField(default="public", max_length=32)),
                ("constraint_statement", models.TextField(blank=True, default="")),
                ("mechanism_sketch", models.JSONField(blank=True, null=True)),
                ("generation", models.PositiveIntegerField(default=0)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("captured", "Captured"),
                            ("clarifying", "Clarifying"),
                            ("interpreted", "Interpreted"),
                            ("ratify_pending", "Ratify pending"),
                            ("admitted", "Admitted"),
                            ("implementing", "Implementing"),
                            ("configuring", "Configuring"),
                            ("verifying", "Verifying"),
                            ("fulfilled", "Fulfilled"),
                            ("rejected", "Rejected"),
                            ("revert_pending", "Revert pending"),
                            ("reverted", "Reverted"),
                        ],
                        default="captured",
                        max_length=16,
                    ),
                ),
                ("activation_applied_at", models.DateTimeField(blank=True, null=True)),
                ("verify_started_at", models.DateTimeField(blank=True, null=True)),
                ("decision_reason", models.TextField(blank=True, default="")),
                ("extra", models.JSONField(blank=True, default=dict)),
                (
                    "ratify_question",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="ratified_directives",
                        to="core.deferredquestion",
                    ),
                ),
                (
                    "revert_question",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="reverted_directives",
                        to="core.deferredquestion",
                    ),
                ),
                (
                    "baseline_snapshot",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="baseline_of_directives",
                        to="core.factoryscoresnapshot",
                    ),
                ),
                (
                    "post_snapshot",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="post_of_directives",
                        to="core.factoryscoresnapshot",
                    ),
                ),
                (
                    "source_event",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="directives",
                        to="core.incomingevent",
                    ),
                ),
                (
                    "ticket",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="directives",
                        to="core.ticket",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_directive",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="CriticVerdict",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("transition", models.CharField(max_length=64)),
                ("head_sha", models.CharField(blank=True, default="", max_length=64)),
                ("grader_identity", models.CharField(max_length=255)),
                ("items", models.JSONField(blank=True, default=list)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="critic_verdicts", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_critic_verdict",
                "ordering": ["-recorded_at"],
            },
        ),
        migrations.CreateModel(
            name="CriticFinding",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("transition", models.CharField(max_length=64)),
                ("rubric_item", models.CharField(max_length=64)),
                (
                    "status",
                    models.CharField(
                        choices=[("fail", "Fail"), ("instrumentation_gap", "Instrumentation gap")],
                        default="fail",
                        max_length=32,
                    ),
                ),
                ("adversarial_question", models.CharField(blank=True, default="", max_length=255)),
                ("detail", models.TextField(blank=True, default="")),
                ("head_sha", models.CharField(blank=True, default="", max_length=64)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="critic_findings", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_critic_finding",
                "ordering": ["-recorded_at"],
            },
        ),
        migrations.CreateModel(
            name="CriticDispatch",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("transition", models.CharField(max_length=64)),
                ("head_sha", models.CharField(blank=True, default="", max_length=64)),
                (
                    "state",
                    models.CharField(
                        choices=[("dispatched", "Dispatched"), ("resolved", "Resolved")],
                        default="dispatched",
                        max_length=32,
                    ),
                ),
                ("deadline", models.DateTimeField(blank=True, null=True)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=1)),
                ("dispatched_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "task",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="critic_dispatches",
                        to="core.task",
                    ),
                ),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="critic_dispatches", to="core.ticket"
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "critic dispatches",
                "db_table": "teatree_critic_dispatch",
                "ordering": ["-dispatched_at"],
            },
        ),
        migrations.CreateModel(
            name="AttachmentManifest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("entries", models.JSONField(default=list)),
                ("recorded_by", models.CharField(blank=True, default="", max_length=255)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="attachment_manifests",
                        to="core.ticket",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_attachment_manifest",
                "ordering": ["-recorded_at"],
            },
        ),
        migrations.CreateModel(
            name="TicketDmThread",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("channel", models.CharField(blank=True, default="", max_length=64)),
                ("root_ts", models.CharField(blank=True, default="", max_length=64)),
                ("generation", models.PositiveIntegerField(default=0)),
                (
                    "ticket",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE, related_name="dm_thread", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_ticket_dm_thread",
            },
        ),
        migrations.CreateModel(
            name="TicketDmPost",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("generation", models.PositiveIntegerField()),
                ("channel", models.CharField(max_length=64)),
                ("slack_ts", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "question",
                    models.ForeignKey(
                        blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to="core.deferredquestion"
                    ),
                ),
                (
                    "thread",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="posts", to="core.ticketdmthread"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_ticket_dm_post",
            },
        ),
        migrations.CreateModel(
            name="TicketTransition",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("from_state", models.CharField(max_length=32)),
                ("to_state", models.CharField(max_length=32)),
                ("triggered_by", models.CharField(blank=True, max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "session",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="transitions",
                        to="core.session",
                    ),
                ),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="transitions", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_tickettransition",
                "ordering": ["created_at"],
            },
        ),
        migrations.CreateModel(
            name="TrustedIdentity",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "platform",
                    models.CharField(
                        choices=[
                            ("github", "GitHub"),
                            ("gitlab", "GitLab"),
                            ("slack", "Slack"),
                            ("internal", "Internal"),
                        ],
                        max_length=16,
                    ),
                ),
                ("handle", models.CharField(max_length=128)),
                ("note", models.CharField(blank=True, default="", max_length=255)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "verbose_name_plural": "trusted identities",
                "db_table": "teatree_trusted_identity",
                "ordering": ["platform", "handle"],
                "constraints": [
                    models.UniqueConstraint(fields=("platform", "handle"), name="uniq_trustedidentity_platform_handle")
                ],
            },
        ),
        migrations.CreateModel(
            name="UnclaimedIntakeCandidate",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("issue_url", models.URLField(max_length=512)),
                ("title", models.CharField(blank=True, default="", max_length=512)),
                ("issue_created_at", models.DateTimeField(blank=True, null=True)),
                ("first_seen_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("last_seen_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_unclaimed_intake_candidate",
                "ordering": ["first_seen_at"],
                "constraints": [
                    models.UniqueConstraint(fields=("overlay", "issue_url"), name="uniq_unclaimed_intake_candidate")
                ],
            },
        ),
        migrations.CreateModel(
            name="Worktree",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(max_length=255)),
                (
                    "repo_path",
                    models.CharField(
                        help_text="Repo identifier (e.g. 'org/repo' or a short slug); an older row holds the checkout's absolute path here. The on-disk worktree path lives in extra['worktree_path'].",
                        max_length=500,
                    ),
                ),
                ("branch", models.CharField(max_length=255)),
                (
                    "state",
                    django_fsm.FSMField(
                        choices=[
                            ("created", "Created"),
                            ("provisioned", "Provisioned"),
                            ("services_up", "Services up"),
                            ("ready", "Ready"),
                        ],
                        default="created",
                        max_length=32,
                    ),
                ),
                ("db_name", models.CharField(blank=True, max_length=255)),
                ("compose_project", models.CharField(blank=True, default="", max_length=255)),
                ("extra", models.JSONField(blank=True, default=dict)),
                ("last_used_at", models.DateTimeField(blank=True, null=True)),
                ("last_e2e_run", models.DateTimeField(blank=True, null=True)),
                ("occupied_by", models.CharField(blank=True, default="", max_length=255)),
                ("occupied_by_session", models.CharField(blank=True, default="", max_length=255)),
                ("occupied_at", models.DateTimeField(blank=True, null=True)),
                ("occupancy_expires_at", models.DateTimeField(blank=True, null=True)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="worktrees", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_worktree",
            },
        ),
        migrations.CreateModel(
            name="TaskPart",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=64)),
                ("globs", models.JSONField(default=list)),
                ("branch", models.CharField(max_length=255)),
                ("base_sha", models.CharField(max_length=64)),
                ("integrated_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "task",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE, related_name="part", to="core.task"
                    ),
                ),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="task_parts", to="core.ticket"
                    ),
                ),
                (
                    "worktree",
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="part",
                        to="core.worktree",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_task_part",
            },
        ),
        migrations.CreateModel(
            name="WorktreeEnvOverride",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("key", models.CharField(max_length=255)),
                ("value", models.TextField(blank=True)),
                (
                    "worktree",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="env_overrides", to="core.worktree"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_worktree_env_override",
            },
        ),
        migrations.CreateModel(
            name="EvalScenarioResult",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("scenario_name", models.CharField(max_length=128)),
                ("trial", models.IntegerField(default=0)),
                ("model", models.CharField(blank=True, default="", max_length=64)),
                (
                    "verdict",
                    models.CharField(
                        choices=[("pass", "Pass"), ("fail", "Fail"), ("skip", "Skip"), ("error", "Error")], max_length=8
                    ),
                ),
                ("score", models.FloatField(default=0.0)),
                ("trials", models.PositiveSmallIntegerField(default=1)),
                ("terminal_reason", models.CharField(blank=True, default="", max_length=128)),
                ("is_error", models.BooleanField(default=False)),
                ("tool_calls", models.JSONField(blank=True, default=list)),
                ("matcher_details", models.JSONField(blank=True, default=list)),
                ("judge_rationale", models.CharField(blank=True, default="", max_length=512)),
                ("cost_usd", models.FloatField(default=0.0)),
                ("main_cost_usd", models.FloatField(default=0.0)),
                ("aux_cost_usd", models.FloatField(default=0.0)),
                ("input_tokens", models.IntegerField(blank=True, default=None, null=True)),
                ("cache_creation_tokens", models.IntegerField(blank=True, default=None, null=True)),
                ("cache_read_tokens", models.IntegerField(blank=True, default=None, null=True)),
                ("output_tokens", models.IntegerField(blank=True, default=None, null=True)),
                (
                    "run",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="scenario_results",
                        to="core.evalrunrecord",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_eval_scenario_result",
                "ordering": ["scenario_name", "model", "trial"],
                "indexes": [
                    models.Index(fields=["run", "scenario_name"], name="eval_sr_run_scenario_idx"),
                    models.Index(fields=["run", "model"], name="eval_sr_run_model_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="GitHubAppRepository",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("repo_id", models.BigIntegerField()),
                ("confirmed", models.BooleanField(default=False)),
                (
                    "installation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="repositories",
                        to="core.githubappinstallation",
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "GitHub App repositories",
                "db_table": "teatree_github_app_repository",
                "constraints": [
                    models.UniqueConstraint(fields=("installation", "repo_id"), name="uniq_github_app_repository")
                ],
            },
        ),
        migrations.CreateModel(
            name="IntentClassification",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "intent",
                    models.CharField(
                        choices=[
                            ("task", "Task"),
                            ("question", "Question"),
                            ("approval", "Approval"),
                            ("status_update", "Status update"),
                            ("escalation", "Escalation"),
                            ("directive", "Directive"),
                            ("noise", "Noise"),
                        ],
                        max_length=32,
                    ),
                ),
                (
                    "confidence",
                    models.FloatField(
                        validators=[
                            django.core.validators.MinValueValidator(0.0),
                            django.core.validators.MaxValueValidator(1.0),
                        ]
                    ),
                ),
                ("rationale", models.CharField(blank=True, max_length=255)),
                ("classified_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "event",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="classified_as",
                        to="core.incomingevent",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_intent_classification",
                "ordering": ["-classified_at"],
                "indexes": [models.Index(fields=["intent", "classified_at"], name="teatree_int_intent_d217d6_idx")],
            },
        ),
        migrations.CreateModel(
            name="OperatorGrant",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("forge", models.CharField(max_length=16)),
                ("fingerprint", models.CharField(blank=True, default="", max_length=16)),
                ("expires_at", models.DateTimeField()),
                ("refresh_expires_at", models.DateTimeField(blank=True, null=True)),
                ("scope", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="oauth_grants",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": "teatree_operator_grant",
                "constraints": [models.UniqueConstraint(fields=("user", "forge"), name="unique_operator_user_forge")],
            },
        ),
        migrations.CreateModel(
            name="OperatorIdentity",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("platform", models.CharField(max_length=16)),
                ("handle", models.CharField(max_length=160)),
                ("external_id", models.CharField(blank=True, default="", max_length=160)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="operator_identities",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "operator identities",
                "db_table": "teatree_operator_identity",
                "constraints": [
                    models.UniqueConstraint(fields=("platform", "handle"), name="unique_operator_platform_handle"),
                    models.UniqueConstraint(
                        condition=models.Q(("external_id", ""), _negated=True),
                        fields=("platform", "external_id"),
                        name="unique_operator_platform_external_id",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="GateEscape",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("gate", models.CharField(max_length=80)),
                ("reason", models.TextField()),
                ("actor", models.CharField(max_length=255)),
                (
                    "issuer_kind",
                    models.CharField(
                        choices=[("agent", "Agent"), ("human", "Human"), ("grant", "Owner grant")], max_length=8
                    ),
                ),
                ("issuer_id", models.CharField(max_length=255)),
                ("subject", models.CharField(max_length=1024)),
                ("head", models.CharField(blank=True, max_length=64)),
                ("action_digest", models.CharField(max_length=64)),
                ("session_id", models.CharField(max_length=255)),
                ("call_id", models.CharField(blank=True, max_length=255)),
                ("issued_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("expires_at", models.DateTimeField()),
                ("recorded_at", models.DateTimeField(blank=True, null=True)),
                (
                    "grant",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="escapes",
                        to="core.ownergrant",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_gate_escape",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("gate", "actor", "subject", "head", "action_digest", "session_id", "call_id"),
                        name="uniq_gate_escape_action",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="PendingChatInjection",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("channel", models.CharField(max_length=64)),
                ("slack_ts", models.CharField(max_length=64)),
                ("thread_ts", models.CharField(blank=True, default="", max_length=64)),
                ("user_id", models.CharField(blank=True, default="", max_length=64)),
                ("text", models.TextField()),
                ("bot_mention", models.BooleanField(db_default=False, default=False)),
                ("received_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("answered_at", models.DateTimeField(blank=True, db_index=True, null=True)),
                ("loop_replied_at", models.DateTimeField(blank=True, null=True)),
                ("loop_response_confirmed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "answer_kind",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("", "Unanswered"),
                            ("ack", "Ack"),
                            ("simple", "Simple"),
                            ("delegated", "Delegated"),
                            ("question_reply", "Question reply"),
                            ("session", "Session"),
                            ("priority", "Priority"),
                        ],
                        default="",
                        max_length=16,
                    ),
                ),
                ("eyes_reacted_at", models.DateTimeField(blank=True, null=True)),
                ("coordinator_reaction_retry_at", models.DateTimeField(blank=True, db_index=True, null=True)),
                (
                    "coordinator_reaction_lead",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="core.pendingchatinjection",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_pending_chat_injection",
                "ordering": ["received_at"],
                "constraints": [
                    models.UniqueConstraint(fields=("overlay", "slack_ts"), name="uniq_pendingchat_overlay_ts")
                ],
            },
        ),
        migrations.CreateModel(
            name="Loop",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=64, unique=True)),
                ("script", models.CharField(blank=True, default="", max_length=255)),
                ("run_in_sub_agent", models.BooleanField(default=True)),
                ("description", models.TextField(blank=True, default="")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("delay_seconds", models.PositiveIntegerField(blank=True, null=True)),
                ("daily_at", models.TimeField(blank=True, null=True)),
                ("enabled", models.BooleanField(blank=True, default=None, null=True)),
                ("override_reason", models.TextField(blank=True, default="")),
                ("override_set_at", models.DateTimeField(blank=True, null=True)),
                ("override_expected_lift_at", models.DateTimeField(blank=True, null=True)),
                ("colleague_facing", models.BooleanField(default=False)),
                ("last_run_at", models.DateTimeField(blank=True, null=True)),
                ("woken_at", models.DateTimeField(blank=True, null=True)),
                ("last_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("consecutive_deadline_kills", models.PositiveIntegerField(default=0)),
                ("idle_cpu_seconds", models.FloatField(blank=True, null=True)),
                ("busy_cpu_seconds", models.FloatField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "prompt",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="loops",
                        to="core.prompt",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_loop",
                "ordering": ["name"],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("prompt__isnull", True), ("script__gt", "")),
                            models.Q(("prompt__isnull", False), ("script", "")),
                            _connector="OR",
                        ),
                        name="loop_prompt_xor_script",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("script", ""), ("delay_seconds__isnull", False), _connector="OR"),
                        name="loop_script_requires_delay",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="PromptVersion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("version", models.PositiveIntegerField()),
                ("body", models.TextField()),
                ("params", models.JSONField(blank=True, default=list)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "prompt",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="versions", to="core.prompt"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_prompt_version",
                "ordering": ["prompt", "version"],
                "constraints": [models.UniqueConstraint(fields=("prompt", "version"), name="prompt_version_unique")],
            },
        ),
        migrations.CreateModel(
            name="ReplyDispatch",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("target_ref", models.CharField(max_length=255)),
                ("action_name", models.CharField(max_length=64)),
                ("idempotency_key", models.CharField(max_length=255, unique=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("sent", "Sent"),
                            ("failed", "Failed"),
                            ("dead_letter", "Dead letter"),
                        ],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("body", models.TextField(blank=True)),
                ("error_message", models.TextField(blank=True)),
                ("retry_count", models.PositiveSmallIntegerField(default=0)),
                ("next_retry_at", models.DateTimeField(blank=True, null=True)),
                ("dispatched_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "event",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="dispatches", to="core.incomingevent"
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "reply dispatches",
                "db_table": "teatree_reply_dispatch",
                "ordering": ["-dispatched_at"],
                "indexes": [
                    models.Index(fields=["status", "dispatched_at"], name="teatree_rep_status_47afee_idx"),
                    models.Index(fields=["status", "next_retry_at"], name="teatree_rep_status_52444b_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="ReviewHoldDisposition",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("points", models.JSONField(default=list)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "clearing_verdict",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="cleared_holds",
                        to="core.reviewverdict",
                    ),
                ),
                (
                    "hold",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="hold_dispositions",
                        to="core.reviewverdict",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_review_hold_disposition",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("hold", "clearing_verdict"), name="uniq_review_hold_disposition_pair"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="RubricCriterion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("ordinal", models.IntegerField()),
                ("text", models.TextField()),
                (
                    "status",
                    models.CharField(
                        choices=[("pending", "Pending"), ("pass", "Pass"), ("fail", "Fail")],
                        default="pending",
                        max_length=8,
                    ),
                ),
                ("grader_identity", models.CharField(default="", max_length=255)),
                ("reviewed_sha", models.CharField(default="", max_length=64)),
                ("rationale", models.TextField(blank=True, default="")),
                ("graded_at", models.DateTimeField(blank=True, null=True)),
                (
                    "rubric",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="criteria_set", to="core.rubric"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_rubric_criterion",
                "ordering": ["rubric", "ordinal"],
                "constraints": [
                    models.UniqueConstraint(fields=("rubric", "ordinal"), name="uniq_rubric_criterion_ordinal")
                ],
            },
        ),
        migrations.CreateModel(
            name="SessionAuditRecord",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("audited_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("session_id", models.CharField(max_length=128)),
                ("corpus_entry_id", models.CharField(max_length=128)),
                ("outcome_axis", models.CharField(max_length=64)),
                ("expected_outcome", models.CharField(max_length=64)),
                ("predicted_outcome", models.CharField(max_length=64)),
                (
                    "verdict",
                    models.CharField(
                        choices=[("pass", "Pass"), ("fail", "Fail"), ("skip", "Skip"), ("error", "Error")], max_length=8
                    ),
                ),
                ("oracle", models.CharField(max_length=16)),
                ("judge_rationale", models.CharField(blank=True, default="", max_length=512)),
                ("invariant_results", models.JSONField(blank=True, default=list)),
                ("gate_failure_slugs", models.JSONField(blank=True, default=list)),
                ("nominated_for_label", models.BooleanField(default=False)),
                ("git_sha", models.CharField(blank=True, default="", max_length=64)),
                (
                    "eval_run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="session_audits",
                        to="core.evalrunrecord",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_session_audit",
                "ordering": ["-audited_at"],
                "indexes": [
                    models.Index(fields=["session_id", "audited_at"], name="session_audit_session_idx"),
                    models.Index(fields=["nominated_for_label", "audited_at"], name="session_audit_nominated_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="DirectiveDispatch",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("purpose", models.CharField(choices=[("interpret", "Interpret")], default="interpret", max_length=32)),
                ("generation", models.PositiveIntegerField(default=0)),
                ("dispatched_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "directive",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="dispatches", to="core.directive"
                    ),
                ),
                (
                    "task",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="directive_dispatches",
                        to="core.task",
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "directive dispatches",
                "db_table": "teatree_directive_dispatch",
                "ordering": ["-dispatched_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("directive", "purpose", "generation"),
                        name="uniq_directive_dispatch_directive_purpose_generation",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="AutoReviewDispatch",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("pr_id", models.IntegerField()),
                ("head_sha", models.CharField(max_length=64)),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("deadline", models.DateTimeField(blank=True, null=True)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=1)),
                ("dispatched_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("slug", models.CharField(max_length=255)),
                ("pr_url", models.URLField(blank=True, default="", max_length=512)),
                ("recorded_head_sha", models.CharField(blank=True, default="", max_length=64)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("dispatched", "Dispatched"),
                            ("unverified", "Unverified"),
                            ("resolved", "Resolved"),
                            ("refused", "Refused"),
                            ("superseded", "Superseded by a newer head"),
                        ],
                        default="dispatched",
                        max_length=32,
                    ),
                ),
                (
                    "task",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="auto_review_dispatches",
                        to="core.task",
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "auto review dispatches",
                "db_table": "teatree_auto_review_dispatch",
                "ordering": ["-dispatched_at"],
                "abstract": False,
                "constraints": [
                    models.UniqueConstraint(fields=("slug", "pr_id", "head_sha"), name="uniq_auto_review_slug_pr_head")
                ],
            },
        ),
        migrations.CreateModel(
            name="TaskAttempt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("started_at", models.DateTimeField(auto_now_add=True)),
                ("ended_at", models.DateTimeField(blank=True, null=True)),
                ("error", models.TextField(blank=True)),
                ("exit_code", models.IntegerField(blank=True, null=True)),
                ("artifact_path", models.CharField(blank=True, max_length=500)),
                ("result", models.JSONField(blank=True, default=dict)),
                ("model", models.CharField(blank=True, max_length=128)),
                ("input_tokens", models.IntegerField(blank=True, null=True)),
                ("output_tokens", models.IntegerField(blank=True, null=True)),
                ("cache_read_tokens", models.IntegerField(blank=True, null=True)),
                ("cache_write_tokens", models.IntegerField(blank=True, null=True)),
                ("cost_usd", models.FloatField(blank=True, null=True)),
                ("cost_is_estimated", models.BooleanField(default=True)),
                ("usage_unknown", models.BooleanField(default=False)),
                ("num_turns", models.IntegerField(blank=True, null=True)),
                ("context_tokens", models.PositiveIntegerField(blank=True, null=True)),
                ("context_window_tokens", models.PositiveIntegerField(blank=True, null=True)),
                ("model_fell_back", models.BooleanField(default=False)),
                ("launch_url", models.URLField(blank=True, max_length=500)),
                ("agent_session_id", models.CharField(blank=True, max_length=255)),
                (
                    "lane",
                    models.CharField(
                        blank=True,
                        choices=[("subscription", "Subscription"), ("metered", "Metered"), ("managed", "Managed")],
                        default="",
                        max_length=16,
                    ),
                ),
                ("account", models.CharField(blank=True, default="", max_length=255)),
                ("iteration", models.PositiveIntegerField(default=0)),
                ("error_fingerprint", models.CharField(blank=True, default="", max_length=64)),
                (
                    "outcome",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("success", "Success"),
                            ("refusal", "Refusal"),
                            ("crash", "Crash"),
                            ("parked", "Parked"),
                        ],
                        default="",
                        max_length=16,
                    ),
                ),
                (
                    "failure_kind",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("unrecorded", "No reason recorded"),
                            ("unclassified", "Unclassified"),
                            ("lease_lost", "Lease lost to another worker"),
                            ("lease_expired", "Lease expired and was reaped"),
                            ("runtime_ceiling", "Runtime ceiling exceeded"),
                            ("usage_limit_parked", "Halted on a usage window"),
                            ("no_sandbox_slot", "Waiting for a sandbox slot"),
                            ("checkpoint_interrupted", "Interrupted for a deploy checkpoint"),
                            ("credential_exhausted", "Credentials exhausted"),
                            ("credential_missing", "No credential configured"),
                            ("harness_config_invalid", "Invalid harness configuration"),
                            ("overlay_unknown", "Overlay not installed or misnamed"),
                            ("harness_crash", "Harness crashed"),
                            ("harness_control_timeout", "Harness control request timed out"),
                            ("outage", "Network or API outage"),
                            ("result_error", "Run ended without a clean result"),
                            ("resume_refused", "Resume ended without taking a turn"),
                            ("result_schema_invalid", "Result envelope violated the schema"),
                            ("provision_failed", "Worktree provisioning failed"),
                            ("landing_unverified", "Work never landed"),
                            ("no_result_envelope", "No result envelope produced"),
                            ("evidence_missing", "Required evidence missing"),
                            ("recording_refused", "Recording refused by a gate"),
                            ("venue_limit", "Reviewer venue could not read the evidence"),
                            ("plan_missing", "No plan recorded before an implementing dispatch"),
                            ("review_unrecordable", "Review verdict could not be recorded"),
                            ("issue_closed", "Issue already closed on the forge"),
                            ("cancelled", "Cancelled by an operator"),
                            ("superseded", "Superseded by rework"),
                            ("agent_abandoned", "Agent failed the task without a reason"),
                            ("head_superseded", "PR head advanced past the reviewed tree"),
                            ("cli_too_old_for_model", "Claude Code too old for the configured model"),
                            ("plan_stale", "Plan not current at the CODED transition"),
                            ("database_locked", "Control database was locked past the wait"),
                            ("context_exhausted", "Context window exhausted"),
                            ("capability_missing", "No identity may perform the action"),
                            ("harness_refused", "Harness refused the dispatch before any side effect"),
                            ("interrupted", "Run interrupted from outside"),
                            ("test_login_refused", "The target refused the login"),
                            ("admission_held", "Waiting for admission"),
                            ("checkout_parked", "Waiting for its checkout"),
                            ("operator_paused", "Paused by an operator"),
                            ("review_held", "Review held until the checkout and the forge agree on the head"),
                            ("window_held", "Held until the target's open window"),
                        ],
                        default="",
                        max_length=32,
                    ),
                ),
                ("reasoning_effort", models.CharField(blank=True, default="", max_length=16)),
                ("skills_loaded", models.JSONField(blank=True, default=list)),
                ("selected_harness", models.CharField(blank=True, default="", max_length=128)),
                ("selected_provider", models.CharField(blank=True, default="", max_length=128)),
                ("selected_model", models.CharField(blank=True, default="", max_length=255)),
                ("route_candidate_index", models.PositiveIntegerField(blank=True, null=True)),
                ("route_source_skill", models.CharField(blank=True, default="", max_length=255)),
                ("fallback_reason", models.TextField(blank=True, default="")),
                ("park_repeats", models.PositiveIntegerField(default=0)),
                ("kept_ref", models.CharField(blank=True, db_default="", default="", max_length=255)),
                ("pushed_sha", models.CharField(blank=True, db_default="", default="", max_length=64)),
                (
                    "fallback_from_attempt",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="fallback_attempts",
                        to="core.taskattempt",
                    ),
                ),
                (
                    "task",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="attempts", to="core.task"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_taskattempt",
                "indexes": [
                    models.Index(
                        fields=[
                            "started_at",
                            "model",
                            "lane",
                            "cost_is_estimated",
                            "cost_usd",
                            "input_tokens",
                            "output_tokens",
                            "cache_read_tokens",
                            "cache_write_tokens",
                            "task",
                        ],
                        name="taskattempt_cost_cover",
                    ),
                    models.Index(fields=["lane", "ended_at"], name="taskattempt_lane_ended"),
                    models.Index(
                        condition=models.Q(("ended_at__isnull", False)),
                        fields=["-ended_at", "-id"],
                        name="taskattempt_recent_ended",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ThreadBinding",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("channel", models.CharField(max_length=64)),
                ("thread_ts", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "ticket",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="slack_threads", to="core.ticket"
                    ),
                ),
            ],
            options={
                "db_table": "teatree_thread_binding",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("overlay", "channel", "thread_ts"), name="uniq_thread_binding_origin"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="SelfImproveFiring",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("detector", models.CharField(max_length=128)),
                ("dedup_key", models.CharField(max_length=255)),
                ("dedup_key_digest", models.CharField(db_index=True, default="", editable=False, max_length=16)),
                ("state_hash", models.CharField(max_length=64)),
                (
                    "severity",
                    models.CharField(choices=[("info", "Info"), ("warn", "Warn"), ("error", "Error")], max_length=16),
                ),
                ("first_fired_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("last_fired_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "last_action",
                    models.CharField(
                        choices=[
                            ("log", "Log"),
                            ("statusline", "Statusline"),
                            ("slack", "Slack"),
                            ("ticket", "Ticket"),
                            ("auto_fix", "Auto-fix"),
                        ],
                        default="log",
                        max_length=16,
                    ),
                ),
                ("action_count", models.IntegerField(default=1)),
                ("payload", models.JSONField(blank=True, default=dict)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                (
                    "ticket",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="self_improve_firings",
                        to="core.ticket",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_self_improve_firing",
                "ordering": ["-last_fired_at"],
                "indexes": [models.Index(fields=["detector", "last_fired_at"], name="si_firing_det_last_idx")],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("detector", "dedup_key"), name="unique_self_improve_detector_dedup_key"
                    )
                ],
            },
        ),
        migrations.AddIndex(
            model_name="rubric",
            index=models.Index(fields=["ticket", "-created_at"], name="teatree_rub_ticket__3fafb6_idx"),
        ),
        migrations.AddConstraint(
            model_name="roundmetric",
            constraint=models.UniqueConstraint(
                fields=("kind", "ticket", "subject"), name="uniq_round_kind_ticket_subject"
            ),
        ),
        migrations.AddIndex(
            model_name="reviewverdict",
            index=models.Index(fields=["slug", "pr_id", "reviewed_sha"], name="teatree_rev_slug_c3ee61_idx"),
        ),
        migrations.AddConstraint(
            model_name="reviewverdict",
            constraint=models.UniqueConstraint(
                fields=("slug", "pr_id", "reviewed_sha", "reviewer_identity_normalized", "verdict"),
                name="uniq_review_verdict_slug_pr_sha_reviewer_verdict",
            ),
        ),
        migrations.AddIndex(
            model_name="reviewevidence",
            index=models.Index(fields=["ticket", "kind", "recorded_at"], name="teatree_rev_ticket__b2571d_idx"),
        ),
        migrations.AddConstraint(
            model_name="pullrequest",
            constraint=models.UniqueConstraint(fields=("url",), name="unique_pull_request_url"),
        ),
        migrations.AddConstraint(
            model_name="mergevoid",
            constraint=models.UniqueConstraint(
                models.F("host_kind"),
                django.db.models.functions.text.Lower("slug"),
                models.F("pr_id"),
                name="unique_merge_void_per_pr",
            ),
        ),
        migrations.AddConstraint(
            model_name="mergevoid",
            constraint=models.CheckConstraint(
                condition=models.Q(("reason", ""), _negated=True), name="merge_void_reason_required"
            ),
        ),
        migrations.AddConstraint(
            model_name="mergevoid",
            constraint=models.CheckConstraint(
                condition=models.Q(("actor", ""), _negated=True), name="merge_void_actor_required"
            ),
        ),
        migrations.AddConstraint(
            model_name="implementedissuemarker",
            constraint=models.UniqueConstraint(fields=("issue_url", "overlay"), name="uniq_impl_issue_url_overlay"),
        ),
        migrations.AddConstraint(
            model_name="e2emandatoryrun",
            constraint=models.UniqueConstraint(
                fields=("ticket", "head_sha", "spec", "tenant", "target"), name="uniq_e2e_mandatory_run_leg"
            ),
        ),
        migrations.AddIndex(
            model_name="directive",
            index=models.Index(fields=["state", "created_at"], name="directive_state_created_idx"),
        ),
        migrations.AddIndex(
            model_name="directive",
            index=models.Index(fields=["scope_overlay", "state"], name="directive_scope_state_idx"),
        ),
        migrations.AddIndex(
            model_name="criticverdict",
            index=models.Index(fields=["ticket", "transition", "head_sha"], name="teatree_cri_ticket__0ff4f3_idx"),
        ),
        migrations.AddConstraint(
            model_name="criticfinding",
            constraint=models.UniqueConstraint(
                fields=("ticket", "transition", "rubric_item"), name="uniq_critic_finding_ticket_transition_item"
            ),
        ),
        migrations.AddConstraint(
            model_name="criticdispatch",
            constraint=models.UniqueConstraint(
                fields=("ticket", "transition", "head_sha"), name="uniq_critic_dispatch_ticket_transition_head"
            ),
        ),
        migrations.AddConstraint(
            model_name="ticketdmpost",
            constraint=models.UniqueConstraint(fields=("channel", "slack_ts"), name="uniq_ticket_dm_post"),
        ),
        migrations.AddIndex(
            model_name="tickettransition",
            index=models.Index(fields=["ticket", "created_at"], name="teatree_tic_ticket__04a0bd_idx"),
        ),
        migrations.AddIndex(
            model_name="tickettransition",
            index=models.Index(fields=["created_at"], name="teatree_tic_created_e0a381_idx"),
        ),
        migrations.AddConstraint(
            model_name="taskpart",
            constraint=models.UniqueConstraint(
                condition=models.Q(("integrated_at__isnull", True)),
                fields=("ticket", "name"),
                name="task_part_name_is_unique_while_open",
            ),
        ),
        migrations.AddConstraint(
            model_name="worktreeenvoverride",
            constraint=models.UniqueConstraint(fields=("worktree", "key"), name="uniq_worktree_env_key"),
        ),
        migrations.CreateModel(
            name="DeploymentModeRecord",
            fields=[
                ("id", models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False)),
                ("mode", models.CharField(choices=[("company", "company"), ("personal", "personal")], max_length=16)),
                ("recorded_at", models.DateTimeField(auto_now_add=True)),
                ("changed_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "teatree_deployment_mode_record",
                "constraints": [
                    models.CheckConstraint(condition=models.Q(("id", 1)), name="deployment_mode_record_singleton")
                ],
            },
        ),
        # Reverse deletes nothing: the tables drop next, and a delete would leave PostgreSQL trigger events pending on them.
        migrations.RunPython(_seed_defaults, migrations.RunPython.noop),
    ]
