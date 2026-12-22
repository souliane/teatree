from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0032_ticketprioritychange_requested_by"),
    ]

    operations = [
        migrations.AddField(
            model_name="dashboardpost",
            name="key",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddConstraint(
            model_name="dashboardpost",
            constraint=models.UniqueConstraint(
                condition=models.Q(("key", ""), _negated=True), fields=("key",), name="dashboard_post_key_unique"
            ),
        ),
    ]
