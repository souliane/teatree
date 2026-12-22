from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0028_dashboard_post"),
    ]

    operations = [
        migrations.RemoveField(model_name="factoryfigures", name="control_storage"),
    ]
