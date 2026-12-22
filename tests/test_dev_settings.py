"""Tests for teatree.settings, teatree.urls, teatree.wsgi and teatree.__main__."""

import importlib
import os
import subprocess
import sys
from unittest.mock import patch

from django.contrib.staticfiles.views import serve as serve_static
from django.test import override_settings
from django.urls import resolve, reverse

from teatree.settings import _debug_enabled
from tests._settings_probe import settings_values


def test_settings_importable():
    """Importing the module should execute it without errors."""
    mod = importlib.import_module("teatree.settings")
    assert mod.SECRET_KEY == "teatree-dev-insecure"
    # DEBUG is COMPUTED from FACTORY_DEBUG, so asserting a constant here would pin the
    # RUNNER'S environment rather than the code, and turn red wherever a deployment
    # sets FACTORY_DEBUG=0. Assert the wiring; the value contract itself is pinned
    # environment-independently by `test_debug_follows_the_environment`.
    assert mod.DEBUG is _debug_enabled()
    assert mod.USE_TZ is True
    assert mod.ROOT_URLCONF == "teatree.urls"
    assert "default" in mod.DATABASES
    assert mod.DATABASES["default"]["ENGINE"] == "teatree.db.postgres"
    assert "teatree.core" in mod.INSTALLED_APPS
    assert "teatree.agents" in mod.INSTALLED_APPS
    assert "teatree.backends" in mod.INSTALLED_APPS
    assert isinstance(mod.LOGGING, dict)
    assert mod.LOGGING["version"] == 1
    assert mod.STATIC_URL == "static/"


class TestSuiteSettingsMirrorProduction:
    """The suite must resolve dates in production's zone, and actually run on its own settings.

    Django's global ``TIME_ZONE`` default is ``America/Chicago``, so omitting it from
    ``tests/django_settings.py`` put every ``localdate()`` boundary at 05:00/06:00 UTC —
    inside the window this repo's CI runs in — while production resolves them at 00:00
    UTC. That is what turned a once-a-cycle rollover into a shuffle-lane red on an
    unrelated PR.
    """

    def test_timezone_matches_production(self) -> None:
        prod = importlib.import_module("teatree.settings")
        suite = importlib.import_module("tests.django_settings")
        assert getattr(suite, "TIME_ZONE", None) == prod.TIME_ZONE
        assert getattr(suite, "USE_TZ", None) is prod.USE_TZ

    def test_the_active_settings_are_the_suite_settings(self) -> None:
        # pytest-django ranks an ambient DJANGO_SETTINGS_MODULE above the ini key, so
        # without the ``--ds`` in addopts a shell that exports it runs the whole suite
        # against production settings — a different DB and a different TIME_ZONE.
        from django.conf import settings

        assert settings.SETTINGS_MODULE == "tests.django_settings"

    def test_a_session_under_production_settings_is_refused_before_any_test(self, tmp_path) -> None:
        # Dropping addopts lets an ambient DJANGO_SETTINGS_MODULE win; a subset run then fails
        # on whatever touches ConfigSetting first, which reads as an order-dependent test.
        env = {key: value for key, value in os.environ.items() if key not in {"T3_CONTROL_DB_DIR", "XDG_DATA_HOME"}}
        env |= {"DJANGO_SETTINGS_MODULE": "teatree.settings", "HOME": str(tmp_path)}
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-o", "addopts=", "-p", "no:cacheprovider", "--co", "-q", __file__],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=50,
        )
        assert result.returncode == 4, result.stdout + result.stderr
        assert "tests.django_settings" in result.stderr


def test_main_module_sets_settings_and_delegates():
    """Importing __main__ should work and main() should set DJANGO_SETTINGS_MODULE."""
    mod = importlib.import_module("teatree.__main__")

    with patch("django.core.management.execute_from_command_line") as mock_exec:
        mod.main()

    mock_exec.assert_called_once()
    import os

    assert os.environ["DJANGO_SETTINGS_MODULE"] == "teatree.settings"


def test_debug_defaults_on_and_env_disables_it(monkeypatch):
    """DEBUG is on by default (local-dev convenience) but FACTORY_DEBUG=0 turns it off."""
    monkeypatch.delenv("FACTORY_DEBUG", raising=False)
    assert _debug_enabled() is True

    monkeypatch.setenv("FACTORY_DEBUG", "0")
    assert _debug_enabled() is False
    monkeypatch.setenv("FACTORY_DEBUG", "false")
    assert _debug_enabled() is False
    monkeypatch.setenv("FACTORY_DEBUG", "off")
    assert _debug_enabled() is False

    monkeypatch.setenv("FACTORY_DEBUG", "1")
    assert _debug_enabled() is True
    monkeypatch.setenv("FACTORY_DEBUG", "")
    assert _debug_enabled() is True


def test_admin_is_mounted_regardless_of_debug():
    """/admin/ mounts unconditionally — no longer gated on DEBUG (the deploy footgun)."""
    with override_settings(DEBUG=False):
        assert reverse("admin:index") == "/admin/"
    with override_settings(DEBUG=True):
        assert reverse("admin:index") == "/admin/"


def test_static_is_served_off_debug():
    """Admin static assets resolve to the finder-serve view even with DEBUG off.

    gunicorn does not wrap the app with runserver's dev static handler, so the
    urlconf serves static itself (`insecure=True`) — otherwise the admin renders
    unstyled under the production WSGI server.
    """
    with override_settings(DEBUG=False):
        match = resolve("/static/admin/css/base.css")
    assert match.func is serve_static
    assert match.kwargs.get("insecure") is True


def test_wsgi_application_is_a_callable():
    """teatree.wsgi exposes a WSGI `application` callable for gunicorn."""
    mod = importlib.import_module("teatree.wsgi")
    assert callable(mod.application)


def test_debug_follows_the_environment():
    """``settings.DEBUG`` is derived from ``FACTORY_DEBUG`` at import, in both directions, in a fresh interpreter."""
    for value, expected in (("0", False), ("1", True)):
        loaded = settings_values("DEBUG", FACTORY_DEBUG=value, FACTORY_SECRET_KEY="a-key-for-the-deployed-branch")
        assert loaded == {"DEBUG": expected}, f"FACTORY_DEBUG={value} must yield DEBUG={expected}"
