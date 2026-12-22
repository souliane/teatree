import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0027_merge_task_recovery_join"),
    ]

    operations = [
        migrations.CreateModel(
            name="DashboardPost",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overlay", models.CharField(blank=True, default="", max_length=64)),
                ("ts", models.CharField(max_length=64, unique=True)),
                ("thread_ts", models.CharField(blank=True, db_index=True, default="", max_length=64)),
                ("text", models.TextField()),
                ("posted_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "teatree_dashboard_post",
            },
        ),
    ]
