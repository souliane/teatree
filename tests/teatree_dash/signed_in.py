from django.contrib.auth import get_user_model
from django.test import Client

from teatree.core.models import OperatorIdentity
from teatree.core.operator_auth.dashboard_roles import DashRole, grant
from teatree.ops.models import Operator


def signed_in(handle: str, role: DashRole) -> Client:
    user = get_user_model().objects.create(username=handle)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=handle)
    Operator.objects.create(gitlab_handle=handle, slack_id=f"U0{handle.upper()}", role=role.name.lower(), user=user)
    grant(user.pk, role)
    client = Client()
    client.force_login(user)
    return client
