from django.contrib import admin
from django.contrib.staticfiles.storage import staticfiles_storage
from django.contrib.staticfiles.views import serve as serve_static
from django.urls import include, path, re_path
from django.views.generic.base import RedirectView

from teatree.core.operator_auth.landing import LANDING_ROUTE
from teatree.core.operator_auth.operator_login import consume_local_login_link
from teatree.core.operator_auth.operator_oauth import finish_login, start_approval_consent, start_login
from teatree.operators.forge_sign_in import forge_sign_in
from teatree.user_secrets.views import connect_callback_view, connect_view, remove_view, secrets_view

urlpatterns = [
    path("", RedirectView.as_view(pattern_name=LANDING_ROUTE, permanent=False), name="root"),
    # Browsers request /favicon.ico unprompted on any page that declares no icon
    # link. The dash templates declare one; Django's admin does not, so the admin
    # index 404'd on every real-browser load (the console guard's response listener
    # records that as an error). Serving it at the site root covers every page,
    # declared link or not, and shares the ONE brand mark the dash base template
    # loads.
    path(
        "favicon.ico",
        RedirectView.as_view(url=staticfiles_storage.url("dash/favicon.png"), permanent=True),
        name="favicon",
    ),
    # A person's own secrets, listed and connected from the dashboard.
    path("dash/me/secrets/", secrets_view, name="user-secrets"),
    path("dash/me/secrets/<int:pk>/remove/", remove_view, name="user-secret-remove"),
    path("dash/me/secrets/connect/<str:kind>/", connect_view, name="user-secret-connect"),
    path("dash/me/secrets/connect/<str:kind>/callback/", connect_callback_view, name="user-secret-connect-callback"),
    # Both sign-in pages offer the forge only: the project has no password sign-in.
    path("login/", forge_sign_in, name="login"),
    path("admin/login/", forge_sign_in),
    path("login/local/<str:key>/", consume_local_login_link, name="local-login"),
    path("login/oauth/<str:forge>/start/", start_login, name="operator-oauth-start"),
    path("login/oauth/<str:forge>/approvals/", start_approval_consent, name="operator-oauth-approvals"),
    path("login/oauth/<str:forge>/callback/", finish_login, name="operator-oauth-callback"),
    # The first-party admin dashboard — ticket-FSM kanban, health, and
    # loop control.
    path("dash/", include("teatree.dash.urls", namespace="dash")),
    # Mounted unconditionally — the admin is the operator's observability window
    # and must not depend on DEBUG. It stays protected by the session gate.
    path("admin/", admin.site.urls),
    # Serve the admin's own static assets from the finders under a production
    # WSGI server (gunicorn) with DEBUG off — Django's ``runserver`` did this via
    # the dev static handler, which gunicorn does not wrap. ``insecure=True`` is
    # Django's sanctioned finder-serve for a single-operator loopback tool that
    # has no separate static server in front of it.
    re_path(r"^static/(?P<path>.*)$", serve_static, {"insecure": True}),
]
