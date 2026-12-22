from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("core", "0034_one_store_of_a_persons_identities")]

    operations = [migrations.DeleteModel(name="TrustedIdentity")]
