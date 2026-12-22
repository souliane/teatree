from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0023_merge_section_13_second_join"),
    ]

    operations = [
        migrations.DeleteModel(name="Publication"),
    ]
