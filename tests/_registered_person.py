from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractBaseUser

from teatree.core.models import OperatorIdentity
from teatree.core.operator_auth.dashboard_roles import DashRole, grant


def registered(*keys: str, role: DashRole | None = DashRole.ADMIN) -> AbstractBaseUser:
    """A person holding the dashboard *role* who registered each ``platform:handle`` of *keys*."""
    user = get_user_model().objects.create(username=keys[0].replace(":", "-"))
    grant(user.pk, role)
    for key in keys:
        platform, handle = key.split(":", 1)
        OperatorIdentity.objects.create(user=user, platform=platform, handle=handle)
    return user
