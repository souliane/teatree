"""The Django settings of the teatree project: the admin, the dashboard, the worker and the instance app.

Every value an instance sets comes from a ``FACTORY_*`` environment variable; the forge writer and the
dashboard end-to-end lane derive their own settings from this module.
"""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from teatree.config import default_logging
from teatree.config.control_database import control_db_url, databases
from teatree.config.setting_parsers import (
    _parse_env_allowed_hosts,
    _parse_env_bool_default_off,
    _parse_env_bool_default_on,
    _parse_env_csrf_origins,
    _parse_env_session_hours,
)
from teatree.core.factory.report import configure_reporting
from teatree.django_secret_key import KEY_FILE, KEY_VARIABLE, stored_key
from teatree.operators.sign_in_backend import SIGN_IN_BACKEND
from teatree.paths import (
    CODE_REPO_ROOT,
    DATA_DIR,
    DATA_DIR_AUTO_ISOLATED,
    GITLAB_EVENTS_WATERMARK_DIRNAME,
    IsolatedEnvDir,
    control_state_dir_in,
)
from teatree.seam_default import overlay_settings
from teatree.task_queues import tasks_setting

_DATA_DIR = DATA_DIR
if DATA_DIR_AUTO_ISOLATED:
    IsolatedEnvDir(_DATA_DIR).open_for(CODE_REPO_ROOT)
_DATA_DIR.mkdir(parents=True, exist_ok=True)

_CONTROL_STATE_DIR = control_state_dir_in(_DATA_DIR, env=os.environ)


def _debug_enabled() -> bool:
    """Whether ``DEBUG`` is on — env-gated so it can differ per service.

    Default on preserves local-dev convenience (rich error pages). Nothing
    functional depends on it: ``/admin/`` mounts unconditionally and the
    admin authentication uses a staff session, independent of ``DEBUG``.
    A long-running Django process with DEBUG on grows
    ``connection.queries`` unboundedly, so every long-running service (the
    worker AND the admin) sets ``FACTORY_DEBUG=0`` to run with DEBUG off.
    """
    return _parse_env_bool_default_on(os.environ.get("FACTORY_DEBUG", ""))


DEBUG = _debug_enabled()

DJANGO_KEY_VARIABLE = KEY_VARIABLE
SECRET_KEY_FILE = KEY_FILE
_LOCAL_SECRET_KEY = "teatree-dev-insecure"  # noqa: S105 — the local development value; DEBUG off never uses it


def _secret_key() -> str:
    """The key from the environment, else from the key file; with DEBUG off one of them must hold it."""
    key = os.environ.get(DJANGO_KEY_VARIABLE, "").strip() or stored_key(SECRET_KEY_FILE)
    if key or DEBUG:
        return key or _LOCAL_SECRET_KEY
    msg = f"{DJANGO_KEY_VARIABLE} is unset while DEBUG is off and {SECRET_KEY_FILE} holds no key: set one of them."
    raise ImproperlyConfigured(msg)


SECRET_KEY = _secret_key()
ALLOWED_HOSTS = [
    "localhost",
    "127.0.0.1",
    "[::1]",
    *_parse_env_allowed_hosts(os.environ.get("FACTORY_ALLOWED_HOSTS", "")),
]
CSRF_TRUSTED_ORIGINS = _parse_env_csrf_origins(os.environ.get("FACTORY_CSRF_TRUSTED_ORIGINS", ""))
_TRUST_FORWARDED_PROTO = _parse_env_bool_default_off(os.environ.get("FACTORY_TRUST_FORWARDED_PROTO", ""))
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if _TRUST_FORWARDED_PROTO else None
SESSION_COOKIE_SECURE = _TRUST_FORWARDED_PROTO
CSRF_COOKIE_SECURE = _TRUST_FORWARDED_PROTO
INTERNAL_IPS = ["127.0.0.1"]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # First app listed wins a duplicated command: this one shadows `makemigrations` with db-free checks.
    "teatree.core",
    "django_linear_migrations",
    "django_rich",
    "django_tasks_db",
    "teatree.agents",
    "teatree.backends",
    "teatree.loops",
    "ac_ui",
    "teatree.dash",
    "teatree.ops",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Serve STATIC_ROOT from WSGI so /static/ works under gunicorn with DEBUG off
    # (Django's staticfiles app serves nothing without runserver). Placed directly
    # after SecurityMiddleware per WhiteNoise's documented ordering.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "teatree.core.middleware.PortCookieIsolationMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # Collapse the repeated config / preset / loop reads one dashboard render issues
    # into one each for the view.
    "teatree.core.middleware.RequestScopedReadCacheMiddleware",
    "teatree.core.middleware.OperatorLoginRequiredMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # Signs out a person whose operator registry row was deactivated or removed since they signed in.
    "teatree.operators.active_operator.ActiveOperatorMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "teatree.urls"

# A person signs in through the forge or a single-use link from `t3 admin`, never with a password.
AUTHENTICATION_BACKENDS = [SIGN_IN_BACKEND]
SESSION_COOKIE_AGE = _parse_env_session_hours(os.environ.get("FACTORY_SESSION_HOURS", "")) * 60 * 60

# Project-level templates dir, searched before any app's — where the /admin/
# re-skin lives (``admin/base_site.html``). A DIRS entry (not an app-dir override)
# is the robust way to win over ``django.contrib.admin``'s own base_site, which is
# listed earlier in INSTALLED_APPS. Mirrored in ``tests/django_settings.py`` so the
# admin snapshot renders identically under pytest and the generator hook.
_PROJECT_TEMPLATES = Path(__file__).resolve().parent / "templates"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [str(_PROJECT_TEMPLATES)],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "teatree.ops.context_processors.project_name",
            ],
        },
    },
]

# PostgreSQL only: with no URL configured the first query refuses, never another database.
DATABASES = databases(control_db_url())
DATABASE_ROUTERS = ["teatree.config.review_write_router.ReviewConfigWriteRouter"]

# Verified webhook deliveries the database could not take wait here; the worker drains them.
WEBHOOK_SPOOL_DIR = str(_CONTROL_STATE_DIR / "webhook-spool")
# When each GitLab events subscription was first pulled here; earlier messages are never replayed.
GITLAB_EVENTS_WATERMARK_DIR = str(_CONTROL_STATE_DIR / GITLAB_EVENTS_WATERMARK_DIRNAME)

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
# collectstatic target — WhiteNoise serves the collected tree from here under
# gunicorn (DEBUG off), in the operator-owned data dir a headless deploy provisions.
# Created here because WhiteNoise warns about an absent STATIC_ROOT when its middleware is built.
_STATIC_ROOT = _DATA_DIR / "staticfiles"
_STATIC_ROOT.mkdir(parents=True, exist_ok=True)
STATIC_ROOT = str(_STATIC_ROOT)

LOGGING = default_logging("teatree")

# A process that can run the event handlers handles an accepted forge event at once, with no row.
FACTORY_HANDLE_EVENTS_IN_PROCESS = True
FACTORY_CLAUDE_STATUSLINE_STATE_DIR = "/tmp/claude-statusline"  # noqa: S108 — fixed agent-controlled path, not user input

TASKS = tasks_setting()
FACTORY_JOB_DEADLINES = overlay_settings.SEAT_DEADLINES

# Repair-loop per-phase iteration budget. A ticket-phase may re-queue at
# most this many attempts before the re-queue chokepoint
# (``reclaim_orphaned_claims``) refuses with ``MaxIterationsExceeded`` — a
# visible budget replacing the time-only 24h stale-task expiry. Floored at 1.
MAX_PHASE_ITERATIONS = 5

# Error reporting starts only when FACTORY_ERROR_REPORT_DSN is set; teatree.core.factory.report owns it.
configure_reporting()
