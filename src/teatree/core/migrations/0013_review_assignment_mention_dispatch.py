from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0012_criterion_delivery")]

    operations = [
        migrations.AddField(
            model_name="reviewassignment",
            name="mention_dispatch",
            field=models.CharField(
                blank=True, choices=[("pending", "Pending"), ("covered", "Covered")], default="", max_length=8
            ),
        ),
    ]
