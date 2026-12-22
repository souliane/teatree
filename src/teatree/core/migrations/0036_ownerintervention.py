import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0035_delete_trustedidentity"),
    ]

    operations = [
        migrations.CreateModel(
            name="OwnerIntervention",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("is_gap", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "question",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="intervention",
                        to="core.deferredquestion",
                    ),
                ),
            ],
            options={
                "db_table": "teatree_owner_intervention",
            },
        ),
    ]
