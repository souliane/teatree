"""Where a message points a person at a dashboard page: the factory's own address, else where people sign in."""

from django.conf import settings
from django.urls import reverse

from teatree.core.operator_auth.landing import DASHBOARD_ROUTES
from teatree.core.operator_auth.sign_in_forges import REGISTRY_PLATFORM, sign_in_forges, sign_in_origin

SIGN_IN_FORGE = REGISTRY_PLATFORM


def dashboard_origin() -> str:
    signed_in_at = (sign_in_origin(forge) for forge in (SIGN_IN_FORGE, *sign_in_forges()))
    return next(iter(settings.CSRF_TRUSTED_ORIGINS), "") or next(filter(None, signed_in_at), "")


def dashboard_link(route: str, *args: object) -> str:
    return f"{dashboard_origin()}{reverse(route, args=args, urlconf=DASHBOARD_ROUTES)}"
