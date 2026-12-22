import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from teatree.config.control_database import URL_SETTING
from teatree.config.discovery import overlay_entry_points
from teatree.task_queues import tasks_setting
from tests.pg_engine.databases import TEST_DB_URL_ENV

REPO_ROOT = Path(__file__).resolve().parents[2]

PROJECT = "teatree.settings"
CORE_TESTS = "tests.django_settings"
DASH_E2E = "e2e.dash.settings"
PROVISIONING = "tests.integration.provisioning._self_settings"
FORGE_WRITER = "teatree.forge_writer.settings"

BASE_OF = {
    CORE_TESTS: PROJECT,
    DASH_E2E: PROJECT,
    PROVISIONING: CORE_TESTS,
    FORGE_WRITER: PROJECT,
}

LIST_KEYS = ("INSTALLED_APPS", "MIDDLEWARE", "DATABASE_ROUTERS", "AUTHENTICATION_BACKENDS")
SCALAR_KEYS = (
    "ROOT_URLCONF",
    "TIME_ZONE",
    "USE_TZ",
    "LANGUAGE_CODE",
    "USE_I18N",
    "DEFAULT_AUTO_FIELD",
    "STATIC_URL",
)
COMPARED = (*LIST_KEYS, *SCALAR_KEYS, "TEMPLATES", "TASKS")

type Snapshot = dict[str, list[str]]


@dataclass(frozen=True)
class Change:
    added: frozenset[str] = frozenset()
    dropped: frozenset[str] = frozenset()
    reordered: bool = False


@dataclass(frozen=True)
class Intended:
    change: Change
    reason: str


def intended(reason: str, *, added: tuple[str, ...] = (), dropped: tuple[str, ...] = ()) -> Intended:
    return Intended(Change(frozenset(added), frozenset(dropped)), reason)


def intended_value(reason: str, old: object, new: object) -> Intended:
    return intended(reason, added=(repr(new),), dropped=(repr(old),))


HEADERS = "django.middleware.security.SecurityMiddleware"
WHITENOISE = "whitenoise.middleware.WhiteNoiseMiddleware"
PORT_COOKIE = "teatree.core.middleware.PortCookieIsolationMiddleware"
SESSION = "django.contrib.sessions.middleware.SessionMiddleware"
COMMON = "django.middleware.common.CommonMiddleware"
CSRF = "django.middleware.csrf.CsrfViewMiddleware"
AUTHENTICATION = "django.contrib.auth.middleware.AuthenticationMiddleware"
READ_CACHE = "teatree.core.middleware.RequestScopedReadCacheMiddleware"
LOGIN_GATE = "teatree.core.middleware.OperatorLoginRequiredMiddleware"
MESSAGES = "django.contrib.messages.middleware.MessageMiddleware"
ACTIVE_OPERATOR = "teatree.operators.active_operator.ActiveOperatorMiddleware"
CLICKJACKING = "django.middleware.clickjacking.XFrameOptionsMiddleware"
SCRATCH_LOGIN = "e2e.dash.scratch_login.ScratchOperatorLoginMiddleware"
DATABASE_TASKS = "TASKS.default.BACKEND=django_tasks_db.DatabaseBackend"
DUMMY_TASKS = "TASKS.default.BACKEND=django.tasks.backends.dummy.DummyBackend"

INTENDED: dict[str, dict[str, Intended]] = {
    CORE_TESTS: {
        "INSTALLED_APPS": intended(
            "the test session has no static files",
            dropped=("django.contrib.staticfiles",),
        ),
        "MIDDLEWARE": intended(
            "no https redirect, static serving or framing headers in a test client",
            dropped=(HEADERS, WHITENOISE, CLICKJACKING),
        ),
        "TASKS": intended(
            "tests enqueue on the dummy backend, never a database row", added=(DUMMY_TASKS,), dropped=(DATABASE_TASKS,)
        ),
    },
    DASH_E2E: {
        "MIDDLEWARE": intended(
            "the scratch server serves static files from the finders and signs its browser in",
            added=(SCRATCH_LOGIN,),
            dropped=(WHITENOISE,),
        ),
    },
    PROVISIONING: {},
    FORGE_WRITER: {
        "INSTALLED_APPS": intended(
            "the admin app's checks demand the session middleware this process omits, and it serves no admin page",
            dropped=("django.contrib.admin",),
        ),
        "MIDDLEWARE": intended(
            "the forge writer carries no browser session",
            dropped=(
                WHITENOISE,
                PORT_COOKIE,
                SESSION,
                COMMON,
                CSRF,
                AUTHENTICATION,
                READ_CACHE,
                LOGIN_GATE,
                MESSAGES,
                ACTIVE_OPERATOR,
                CLICKJACKING,
            ),
        ),
        "ROOT_URLCONF": intended_value(
            "the forge writer routes only uploads", "teatree.urls", "teatree.forge_writer.urls"
        ),
    },
}

DUMP_SETTINGS = """
import json
from django.conf import Settings

print(json.dumps({
    name: {key: getattr(Settings(name), key) for key in %r}
    for name in %r
}))
"""

CHECKS = """
from django import setup
from django.conf import settings
from django.core.management import call_command

settings.DATABASES["default"]["ENGINE"] = "tests.pg_engine"
setup()
call_command("check")
call_command("makemigrations", check=True, dry_run=True)
"""

READY_HOOKS = """
import json

import django

django.setup()

from django.db.models.signals import post_save
from teatree.core.coordinator_turn import coordinating_turn_ended
from teatree.core.views import _webhook_persistence as persistence

print(json.dumps({
    "ingest_dispatch": type(persistence._INGEST.dispatch).__name__,
    "loop_waker": persistence._WAKE.waker.__name__,
    "post_save_uids": [str(key[0]) for key, *_ in post_save.receivers],
    "turn_ended_uids": [str(key[0]) for key, *_ in coordinating_turn_ended.receivers],
}))
"""


def flatten(prefix: str, value: object) -> list[str]:
    if isinstance(value, dict):
        return [item for key, nested in value.items() for item in flatten(f"{prefix}.{key}", nested)]
    if isinstance(value, list):
        return [f"{prefix}:{entry}" for entry in value]
    return [f"{prefix}={value}"]


def snapshot(raw: dict[str, Any]) -> Snapshot:
    templates = raw["TEMPLATES"]
    assert isinstance(templates, list)
    assert len(templates) == 1, f"expected exactly one template backend, found {len(templates)}"
    template = templates[0]
    return {
        **{key: [str(item) for item in raw[key]] for key in LIST_KEYS},
        **{key: [repr(raw[key])] for key in SCALAR_KEYS},
        "TASKS": flatten("TASKS", raw["TASKS"]),
        "TEMPLATES.BACKEND": [repr(template["BACKEND"])],
        "TEMPLATES.APP_DIRS": [repr(template["APP_DIRS"])],
        "TEMPLATES.DIRS": list(template["DIRS"]),
        "TEMPLATES.context_processors": list(template["OPTIONS"]["context_processors"]),
    }


def change(base: list[str], items: list[str]) -> Change:
    shared_in_base = [item for item in base if item in items]
    shared_in_items = [item for item in items if item in base]
    return Change(frozenset(items) - set(base), frozenset(base) - set(items), shared_in_base != shared_in_items)


def mismatches(base: Snapshot, module: Snapshot, declared: dict[str, Intended]) -> dict[str, tuple[Change, Change]]:
    found: dict[str, tuple[Change, Change]] = {}
    for key in sorted(module.keys() | declared.keys()):
        actual = change(base.get(key, []), module.get(key, []))
        expected = declared[key].change if key in declared else Change()
        if actual != expected:
            found[key] = (actual, expected)
    return found


def child_environment(home: Path, **extra: str) -> dict[str, str]:
    dropped = {"FACTORY_DEBUG", "DJANGO_SETTINGS_MODULE"}
    inherited = {key: value for key, value in os.environ.items() if key not in dropped}
    return (
        inherited
        | {
            "HOME": str(home),
            "XDG_DATA_HOME": str(home / "data"),
            "T3_DATA_DIR": str(home / "teatree"),
            "T3_CONTROL_DB_DIR": str(home / "control"),
            URL_SETTING: os.environ[TEST_DB_URL_ENV],
            "FACTORY_ERROR_REPORT_DSN": "",
            "PYTHONPATH": os.pathsep.join([str(REPO_ROOT / "src"), str(REPO_ROOT)]),
        }
        | extra
    )


def spawn(code: str, home: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=child_environment(home, **extra),
        timeout=120,
    )


def run_child(code: str, home: Path, **extra: str) -> dict[str, Any]:
    result = spawn(code, home, **extra)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


@pytest.fixture(scope="module")
def snapshots(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    installed = {entry_point.name for entry_point in overlay_entry_points()}
    assert installed == {"t3-teatree"}, f"teatree.settings appends the installed overlay's app; installed: {installed}"
    modules = [PROJECT, *BASE_OF]
    return run_child(DUMP_SETTINGS % (COMPARED, modules), tmp_path_factory.mktemp("settings-probe"))


@pytest.mark.parametrize("module", list(BASE_OF))
def test_each_settings_module_differs_from_its_base_only_as_declared(
    snapshots: dict[str, dict[str, Any]], module: str
) -> None:
    found = mismatches(snapshot(snapshots[BASE_OF[module]]), snapshot(snapshots[module]), INTENDED[module])

    assert not found, f"{module} against {BASE_OF[module]}, as (actual, declared):\n" + "\n".join(
        f"  {key}: {pair}" for key, pair in found.items()
    )


@pytest.mark.parametrize(
    ("key", "tampered", "entry"),
    [
        ("INSTALLED_APPS", lambda raw: [*raw["INSTALLED_APPS"], "scratch.app"], "scratch.app"),
        ("TASKS", lambda _raw: tasks_setting("scratch"), "TASKS.default.QUEUES:scratch"),
    ],
)
def test_the_comparison_reports_an_undeclared_entry_and_a_stale_declaration(
    snapshots: dict[str, dict[str, Any]], key: str, tampered: Callable[[dict[str, Any]], object], entry: str
) -> None:
    root = snapshots[PROJECT]
    base = snapshot(root)
    other = snapshot(root | {key: tampered(root)})

    undeclared = mismatches(base, other, {})
    declared = mismatches(base, other, {key: intended("a test entry", added=(entry,))})

    assert undeclared == {key: (Change(added=frozenset({entry})), Change())}
    assert declared == {}
    assert mismatches(base, base, {key: intended("a stale entry", added=(entry,))}) == {
        key: (Change(), Change(added=frozenset({entry})))
    }


def test_a_reordered_app_list_is_a_difference(snapshots: dict[str, dict[str, Any]]) -> None:
    root = snapshots[PROJECT]
    reversed_apps = {"INSTALLED_APPS": root["INSTALLED_APPS"][::-1]}

    found = mismatches(snapshot(root), snapshot(root | reversed_apps), {})

    assert found == {"INSTALLED_APPS": (Change(reordered=True), Change())}


def test_production_settings_wire_the_loops_ready_hooks(tmp_path: Path) -> None:
    wired = run_child(READY_HOOKS, tmp_path, DJANGO_SETTINGS_MODULE=PROJECT)

    assert wired["ingest_dispatch"] == "DeferredIngestDispatch"
    assert wired["loop_waker"] == "wake_loop_now"
    assert "coordinator_terminal_wake" in wired["post_save_uids"]
    assert "coordinator_turn_wake" in wired["turn_ended_uids"]


@pytest.mark.parametrize("module", [PROJECT, CORE_TESTS, FORGE_WRITER])
def test_system_checks_and_migration_state_pass_under_each_project_settings_module(tmp_path: Path, module: str) -> None:
    result = spawn(CHECKS, tmp_path, DJANGO_SETTINGS_MODULE=module)

    assert result.returncode == 0, result.stderr
