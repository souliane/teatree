from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0020_task_account_owner"),
    ]

    operations = [
        migrations.AddField(
            model_name="factoryfigures",
            name="live_sessions",
            field=models.JSONField(default=None, null=True),
        ),
    ]
