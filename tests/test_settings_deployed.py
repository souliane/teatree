"""``teatree.settings`` as an instance's worker and admin load it: control database, static files, sign-in, keys."""

import ast
import importlib
import pkgutil
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.tasks import DEFAULT_TASK_QUEUE_NAME
from django.test import Client, override_settings
from django.utils.module_loading import import_string

import teatree.loops
from teatree import settings, task_queues
from teatree.config.control_database import ENGINE, MOUNTED_URL_ID, URL_SETTING
from teatree.utils.mounted_secrets import MOUNT_DIR_SETTING
from tests._settings_probe import import_settings, run_django, settings_values

_SECURITY = "django.middleware.security.SecurityMiddleware"
_WHITENOISE = "whitenoise.middleware.WhiteNoiseMiddleware"
_AUTHENTICATION = "django.contrib.auth.middleware.AuthenticationMiddleware"
_LOGIN_GATE = "teatree.core.middleware.OperatorLoginRequiredMiddleware"
_MESSAGES = "django.contrib.messages.middleware.MessageMiddleware"
_ACTIVE_OPERATOR = "teatree.operators.active_operator.ActiveOperatorMiddleware"
_SECRET_READERS = ("teatree.utils.secrets", "teatree.secret_store", "teatree.user_secrets")
_ISOLATED = (
    "import teatree.paths as paths\n"
    "paths.DATA_DIR_AUTO_ISOLATED = {isolated}\n"
    "paths.IsolatedEnvDir.open_for = lambda env_dir, repo_root: print('opened', env_dir.path)"
)


class TestTheControlDatabase:
    _URL = "postgresql://factory:s3cret-word@db.internal:5433/control?sslmode=require"

    def test_the_default_database_is_the_postgresql_database_the_url_names(self) -> None:
        default = settings_values("DATABASES", **{URL_SETTING: self._URL})["DATABASES"]["default"]

        assert (default["ENGINE"], default["NAME"], default["HOST"], default["PORT"]) == (
            ENGINE,
            "control",
            "db.internal",
            "5433",
        )
        assert default["OPTIONS"]["sslmode"] == "require"

    def test_a_venue_that_mounts_the_url_reads_it_from_the_secret(self, tmp_path: Path) -> None:
        (tmp_path / MOUNTED_URL_ID).write_text(self._URL, encoding="utf-8")

        default = settings_values("DATABASES", **{MOUNT_DIR_SETTING: str(tmp_path)})["DATABASES"]["default"]

        assert (default["ENGINE"], default["NAME"]) == (ENGINE, "control")

    def test_without_a_url_the_database_stays_postgresql_with_no_name(self) -> None:
        default = settings_values("DATABASES")["DATABASES"]["default"]

        assert (default["ENGINE"], default["NAME"]) == (ENGINE, "")

    def test_without_a_url_the_first_query_refuses_naming_the_variable(self, tmp_path: Path) -> None:
        result = run_django("migrate", "--no-input", XDG_DATA_HOME=str(tmp_path))

        assert result.returncode != 0
        assert "ControlDatabaseUnsetError" in result.stderr
        assert URL_SETTING in result.stderr

    def test_a_url_that_names_no_postgresql_database_refuses_the_import_without_repeating_it(self) -> None:
        result = import_settings(**{URL_SETTING: "mysql://factory:s3cret-word@db.internal/control"})

        assert result.returncode != 0
        assert URL_SETTING in result.stderr
        assert "s3cret-word" not in result.stderr + result.stdout

    def test_config_writes_pass_the_review_write_router(self) -> None:
        assert settings.DATABASE_ROUTERS == ["teatree.config.review_write_router.ReviewConfigWriteRouter"]

    @pytest.mark.parametrize(("isolated", "opened"), [(True, 1), (False, 0)])
    def test_an_isolated_data_dir_is_opened_only_when_auto_isolated(self, *, isolated: bool, opened: int) -> None:
        result = import_settings(prelude=_ISOLATED.format(isolated=isolated))

        assert result.returncode == 0, result.stderr
        assert len([line for line in result.stdout.splitlines() if line.startswith("opened ")]) == opened


class TestStaticFiles:
    def test_static_root_is_an_absolute_dir_beside_the_data_dir(self) -> None:
        static_root = Path(settings.STATIC_ROOT)

        assert static_root.is_absolute()
        assert static_root.parent == settings._DATA_DIR

    def test_importing_the_settings_creates_static_root_on_a_cold_data_dir(self, tmp_path: Path) -> None:
        loaded = settings_values("STATIC_ROOT", XDG_DATA_HOME=str(tmp_path / "cold"))

        assert Path(str(loaded["STATIC_ROOT"])).is_dir()

    def test_whitenoise_comes_right_after_the_security_middleware(self) -> None:
        assert settings.MIDDLEWARE.index(_WHITENOISE) == settings.MIDDLEWARE.index(_SECURITY) + 1

    def test_whitenoise_is_installed(self) -> None:
        assert import_string(_WHITENOISE) is not None

    def test_collectstatic_runs_on_the_project_settings(self, tmp_path: Path) -> None:
        result = run_django("collectstatic", "--noinput", "--dry-run", "--verbosity", "0", XDG_DATA_HOME=str(tmp_path))

        assert result.returncode == 0, result.stderr

    def test_the_static_files_checks_report_nothing(self, tmp_path: Path) -> None:
        result = run_django("check", "--tag", "staticfiles", "--fail-level", "WARNING", XDG_DATA_HOME=str(tmp_path))

        assert result.returncode == 0, result.stderr


class TestSignIn:
    def test_the_login_gate_comes_after_the_authentication_middleware(self) -> None:
        assert settings.MIDDLEWARE.index(_LOGIN_GATE) > settings.MIDDLEWARE.index(_AUTHENTICATION)

    def test_the_active_operator_check_comes_after_the_messages_middleware(self) -> None:
        assert settings.MIDDLEWARE.index(_ACTIVE_OPERATOR) > settings.MIDDLEWARE.index(_MESSAGES)

    def test_no_auto_login_middleware_is_wired(self) -> None:
        assert not [name for name in settings.MIDDLEWARE if "AutoLogin" in name]

    @pytest.mark.django_db
    @pytest.mark.parametrize("remote_addr", ["127.0.0.1", "10.0.0.7"])
    def test_a_request_without_a_session_is_sent_to_login(self, client: Client, remote_addr: str) -> None:
        response = client.get("/admin/", REMOTE_ADDR=remote_addr)

        assert response.status_code == 302
        assert response.headers["Location"].startswith("/login/")

    @pytest.mark.django_db
    @override_settings(
        ALLOWED_HOSTS=["factory.example.test"],
        CSRF_TRUSTED_ORIGINS=["https://factory.example.test"],
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
    )
    def test_a_sign_out_through_a_tls_proxy_passes_csrf(self) -> None:
        client = Client(enforce_csrf_checks=True)
        client.force_login(get_user_model().objects.create_superuser("factory-admin", email=""))
        proxied = {"HTTP_X_FORWARDED_PROTO": "https", "HTTP_HOST": "factory.example.test"}
        client.get("/admin/", **proxied)

        response = client.post(
            "/admin/logout/",
            {"csrfmiddlewaretoken": client.cookies["csrftoken"].value},
            HTTP_ORIGIN="https://factory.example.test",
            **proxied,
        )

        assert response.status_code in {200, 302}
        assert "_auth_user_id" not in client.session


class TestTheSecretKey:
    def test_the_environment_wins_over_the_key_file(self, tmp_path: Path) -> None:
        (tmp_path / "teatree").mkdir()
        (tmp_path / "teatree" / "django-secret-key").write_text("from-the-file\n", encoding="ascii")

        loaded = settings_values(
            "SECRET_KEY", XDG_DATA_HOME=str(tmp_path), FACTORY_DEBUG="0", FACTORY_SECRET_KEY="from-the-environment"
        )

        assert loaded == {"SECRET_KEY": "from-the-environment"}

    def test_the_key_file_is_read_when_the_environment_names_none(self, tmp_path: Path) -> None:
        (tmp_path / "teatree").mkdir()
        (tmp_path / "teatree" / "django-secret-key").write_text("from-the-file\n", encoding="ascii")

        assert settings_values("SECRET_KEY", XDG_DATA_HOME=str(tmp_path), FACTORY_DEBUG="0") == {
            "SECRET_KEY": "from-the-file"
        }

    def test_an_empty_variable_with_debug_on_keeps_the_local_value(self, tmp_path: Path) -> None:
        loaded = settings_values("SECRET_KEY", "DEBUG", XDG_DATA_HOME=str(tmp_path), FACTORY_SECRET_KEY="")

        assert loaded["DEBUG"] is True
        assert loaded["SECRET_KEY"]

    @pytest.mark.parametrize("off", ["0", "false", "off"])
    def test_debug_off_with_no_key_refuses_naming_the_variable(self, tmp_path: Path, off: str) -> None:
        result = import_settings(XDG_DATA_HOME=str(tmp_path), FACTORY_DEBUG=off)

        assert result.returncode != 0
        assert "FACTORY_SECRET_KEY" in result.stderr


class TestTheSessionLifetime:
    def test_a_session_lasts_the_hours_the_environment_names(self) -> None:
        assert settings_values("SESSION_COOKIE_AGE", FACTORY_SESSION_HOURS="2") == {"SESSION_COOKIE_AGE": 2 * 60 * 60}

    def test_a_blank_value_is_the_twelve_hour_default(self) -> None:
        assert settings_values("SESSION_COOKIE_AGE", FACTORY_SESSION_HOURS="") == {"SESSION_COOKIE_AGE": 12 * 60 * 60}

    @pytest.mark.parametrize("raw", ["abc", "1.5", "0", "-3"])
    def test_a_value_that_is_not_a_whole_number_from_one_refuses_naming_the_variable(self, raw: str) -> None:
        result = import_settings(FACTORY_SESSION_HOURS=raw)

        assert result.returncode != 0
        assert "FACTORY_SESSION_HOURS" in result.stderr


class TestErrorReportingAndSecrets:
    def test_the_settings_start_error_reporting_once_and_import_no_reporting_sdk(self) -> None:
        prelude = (
            "import teatree.core.factory.report as report\nreport.configure_reporting = lambda: print('reporting')"
        )

        result = import_settings(prelude=prelude)

        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines().count("reporting") == 1
        assert not hasattr(settings, "sentry_sdk")

    def test_the_settings_import_no_secret_reader_and_hold_no_token(self) -> None:
        tree = ast.parse(Path(settings.__file__).read_text(encoding="utf-8"))
        imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
        imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}

        assert not [module for module in imported if module.startswith(_SECRET_READERS)]
        assert not [name for name in vars(settings) if name.endswith(("_TOKEN", "_PASSWORD"))]


class TestTaskQueues:
    def test_the_queue_allowlist_covers_every_teatree_queue(self) -> None:
        assert {DEFAULT_TASK_QUEUE_NAME, *task_queues.TASK_QUEUES} <= set(settings.TASKS["default"]["QUEUES"])

    def test_every_loops_module_imports(self) -> None:
        for module in pkgutil.iter_modules(teatree.loops.__path__):
            importlib.import_module(f"teatree.loops.{module.name}")
