import os
import tempfile
from pathlib import Path

import teatree
from teatree.operators.sign_in_backend import SIGN_IN_BACKEND
from teatree.task_queues import tasks_setting
from tests.pg_engine.databases import databases_of_the_test_url

SECRET_KEY = "teatree-tests"
USE_TZ = True
# Django's own default is ``America/Chicago``, so omitting this ran every date-boundary
# assertion against a local midnight at 05:00/06:00 UTC — inside the window this repo's
# CI actually runs in — while production resolves the same dates in UTC.
TIME_ZONE = "UTC"
ROOT_URLCONF = "teatree.urls"
STATIC_URL = "static/"

# The project templates dir (holds the /admin/ re-skin's base_site.html). Mirrors
# ``teatree.settings`` so the admin snapshot renders identically here and in the
# generate-dashboard-snapshot hook.
_PROJECT_TEMPLATES = Path(teatree.__file__).resolve().parent / "templates"

DATABASES = databases_of_the_test_url()
DATABASE_ROUTERS = ["teatree.config.review_write_router.ReviewConfigWriteRouter"]

# A per-process directory, so no test ever queues a delivery into a real control volume.
WEBHOOK_SPOOL_DIR = str(Path(tempfile.gettempdir()) / f"t3-test-webhook-spool-{os.getpid()}")
GITLAB_EVENTS_WATERMARK_DIR = str(Path(tempfile.gettempdir()) / f"t3-test-gitlab-events-not-before-{os.getpid()}")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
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
    "teatree.core.middleware.PortCookieIsolationMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # Carried over from the project settings so the dashboard query-count pins
    # measure the plan production actually runs, memo included.
    "teatree.core.middleware.RequestScopedReadCacheMiddleware",
    "teatree.core.middleware.OperatorLoginRequiredMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "teatree.operators.active_operator.ActiveOperatorMiddleware",
]

AUTHENTICATION_BACKENDS = [SIGN_IN_BACKEND]
# The shipped default of ``teatree.settings``: a sign-in lasts twelve hours.
SESSION_COOKIE_AGE = 12 * 60 * 60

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

TASKS = tasks_setting(backend="django.tasks.backends.dummy.DummyBackend")

FACTORY_CLAUDE_STATUSLINE_STATE_DIR = "/tmp/claude-statusline"
FACTORY_AGENT_HANDOVER = [
    {
        "runtime": "claude-code",
        "telemetry": {
            "provider": "claude-statusline",
            "switch_away_at_percent": 95,
            "switch_back_at_percent": 80,
        },
    },
]
