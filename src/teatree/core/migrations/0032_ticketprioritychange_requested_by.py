from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0031_remove_ticket_expedited"),
    ]

    operations = [
        migrations.AddField(
            model_name="ticketprioritychange",
            name="requested_by",
            field=models.CharField(blank=True, default="", max_length=180),
        ),
    ]
