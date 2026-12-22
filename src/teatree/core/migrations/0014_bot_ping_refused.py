from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0013_review_assignment_mention_dispatch")]

    operations = [
        migrations.AddField(
            model_name="botping",
            name="blocks_digest",
            field=models.CharField(max_length=64, blank=True, default="", db_default=""),
        ),
        migrations.AlterField(
            model_name="botping",
            name="status",
            field=models.CharField(
                choices=[
                    ("sending", "Sending (delivery claimed, in flight)"),
                    ("sent", "Sent"),
                    ("sent_unverified", "Sent (unconfirmed round-trip read)"),
                    ("noop", "Noop (no backend)"),
                    ("failed", "Failed"),
                    ("expired", "Expired (re-delivery abandoned)"),
                    ("logged", "Logged (internal audience, never DM'd)"),
                    ("pulled", "Pulled (status signal, read on demand)"),
                    ("refused", "Refused (breaks the admin message rules)"),
                ],
                max_length=16,
            ),
        ),
    ]
