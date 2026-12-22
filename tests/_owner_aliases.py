"""Register the owner's forge handles the way a deployment does: as an active superuser's identities."""

import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.core.models import OperatorIdentity


def register_owner_aliases(*handles: str, platform: str = "gitlab") -> None:
    user = get_user_model().objects.create_user(f"owner-{uuid.uuid4().hex}", is_superuser=True, is_staff=True)
    for handle in handles:
        OperatorIdentity.objects.create(user=user, platform=platform, handle=handle)


class OwnerNamedCase(TestCase):
    owner_handle = "owner"

    @classmethod
    def setUpTestData(cls) -> None:
        register_owner_aliases(cls.owner_handle)
