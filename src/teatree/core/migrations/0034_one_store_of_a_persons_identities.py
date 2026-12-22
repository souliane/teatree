from django.conf import settings
from django.db import migrations
from django.db.models import Q

from teatree.core.models.operator_identity import identity_key
from teatree.core.operator_auth.dashboard_roles import DashRole

_OWNER, _PUBLIC = "owner", "public"


def _key(platform: str, handle: str) -> tuple[str, str] | None:
    try:
        return tuple(identity_key(platform, handle).split(":", 1))
    except ValueError:
        return None


def move_trusted_identities(apps, schema_editor):
    trusted = apps.get_model("core", "TrustedIdentity")
    # The test database seed replays data migrations on the final schema, where 0032 has dropped this table.
    if "teatree_trusted_identity" not in schema_editor.connection.introspection.table_names():
        return
    identity = apps.get_model("core", "OperatorIdentity")
    user_model = apps.get_model(settings.AUTH_USER_MODEL)
    keys = {key for row in trusted.objects.all() if (key := _key(row.platform, row.handle)) is not None}
    missing = [key for key in sorted(keys) if not identity.objects.filter(platform=key[0], handle=key[1]).exists()]
    if not missing:
        return
    owners = list(user_model.objects.filter(is_active=True, is_superuser=True))
    if len(owners) != 1:
        held = ", ".join(f"{platform}:{handle}" for platform, handle in missing)
        msg = f"{held} name the instance owner, and {len(owners)} active superusers leave the owner unknown"
        raise RuntimeError(msg)
    identity.objects.bulk_create(
        identity(user=owners[0], platform=platform, handle=handle) for platform, handle in missing
    )
    _keep_an_admin(apps, owners[0])


def _keep_an_admin(apps, owner):
    if owner.is_staff or owner.groups.filter(name=DashRole.ADMIN.group).exists():
        return
    roles = apps.get_model("auth", "Group").objects
    owner.groups.remove(*roles.filter(name__in=[role.group for role in DashRole]))
    owner.groups.add(roles.get_or_create(name=DashRole.ADMIN.group)[0])


def restamp_incoming_events(apps, schema_editor):
    event = apps.get_model("core", "IncomingEvent")
    identity = apps.get_model("core", "OperatorIdentity")
    user_model = apps.get_model(settings.AUTH_USER_MODEL)
    admins = user_model.objects.filter(is_active=True).filter(Q(is_staff=True) | Q(groups__name=DashRole.ADMIN.group))
    owned = set(identity.objects.filter(user__in=admins).values_list("platform", "handle"))
    stamped = event.objects.filter(provenance__in=(_OWNER, _PUBLIC)).values_list("pk", "source", "actor", "provenance")
    for pk, source, actor, provenance in stamped.iterator():
        wanted = _OWNER if _key(source, actor) in owned else _PUBLIC
        if wanted != provenance:
            event.objects.filter(pk=pk).update(provenance=wanted)


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("core", "0033_dashboard_post_key"),
    ]

    operations = [
        migrations.RunPython(move_trusted_identities, migrations.RunPython.noop),
        migrations.RunPython(restamp_incoming_events, migrations.RunPython.noop),
    ]
