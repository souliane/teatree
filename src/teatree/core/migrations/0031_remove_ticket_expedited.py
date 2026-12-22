from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0030_add_smoke_short_loop"),
    ]

    operations = [
        migrations.RemoveField(model_name="ticket", name="expedited"),
    ]
