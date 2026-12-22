"""Where a signed-in person lands when no page is named: the dashboard's index."""

from django.urls import reverse

#: The `t3` CLI serves core's routes only, so a page is looked up where the dashboard mounts it.
DASHBOARD_ROUTES = "teatree.urls"
LANDING_ROUTE = "dash:index"


def default_landing() -> str:
    return reverse(LANDING_ROUTE, urlconf=DASHBOARD_ROUTES)
