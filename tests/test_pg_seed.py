# test-path: cross-cutting — drives tests/_pg_seed.py, the test database seed plugin; no src/teatree/ mirror.
"""The seed plugin keeps only what the migrations seed, and stays quiet once a run has destroyed its database."""

import textwrap
from pathlib import Path

import pytest

from tests._child_pytest import run_child_pytest, run_child_pytest_sessions

_CONFTEST = textwrap.dedent(
    """
    import pytest

    from django.db.models.signals import pre_migrate
    from tests._pg_seed import capture_seed


    def require_a_migrated_copy(sender, plan, **kwargs):
        assert not plan, "the child is migrating from scratch instead of using the migrated worker schema"


    pre_migrate.connect(require_a_migrated_copy)


    @pytest.fixture(scope="session")
    def django_db_setup(request, django_db_setup, django_db_blocker):
        with django_db_blocker.unblock():
            capture_seed(request.config)
    """
)
_FLUSHING_TEST = textwrap.dedent(
    """
    from django.test import TransactionTestCase


    class TestFlushed(TransactionTestCase):
        def test_the_database_is_flushed_after_it(self):
            pass
    """
)
_CONFIG = textwrap.dedent(
    """
    [pytest]
    addopts = --ds=tests.django_settings -p tests._pg_seed -p no:cacheprovider
    django_find_project = false
    """
)


@pytest.mark.timeout(300)
def test_the_last_flush_of_a_run_that_destroys_its_database_raises_nothing(tmp_path: Path, child_database: str) -> None:
    result = run_child_pytest(
        tmp_path,
        {"conftest.py": _CONFTEST, "test_flushes.py": _FLUSHING_TEST, "pytest.ini": _CONFIG},
        template=child_database,
        timeout=300,
    )

    assert result.returncode == 0, result.stdout[-2500:] + result.stderr[-1500:]
    assert result.stdout.splitlines()[-1].split(" in ")[0] == "1 passed"


_REUSING_CONFIG = _CONFIG.replace("-p no:cacheprovider", "-p no:cacheprovider --reuse-db")
_STOPPED_RUN = textwrap.dedent(
    """
    import os

    import pytest

    from teatree.core.models import Ticket


    @pytest.mark.django_db(transaction=True)
    def test_a_run_stopped_before_its_flush():
        Ticket.objects.create(issue_url="https://gitlab.com/example-group/example-product/-/issues/1")
        os._exit(77)
    """
)
_NEXT_RUN = textwrap.dedent(
    """
    import pytest

    from teatree.core.models import Loop, Ticket


    @pytest.mark.django_db
    def test_it_starts_from_what_the_migrations_make():
        assert not Ticket.objects.exists()
        assert Loop.objects.exists()
    """
)


@pytest.mark.timeout(300)
def test_rows_a_stopped_run_left_in_a_reused_database_are_not_kept_as_seed(tmp_path: Path, child_database: str) -> None:
    stopped, following = tmp_path / "stopped", tmp_path / "following"
    stopped.mkdir()
    following.mkdir()
    shared = {"conftest.py": _CONFTEST, "pytest.ini": _REUSING_CONFIG}

    first, second = run_child_pytest_sessions(
        [(stopped, {**shared, "test_stopped.py": _STOPPED_RUN}), (following, {**shared, "test_next.py": _NEXT_RUN})],
        template=child_database,
        timeout=300,
    )

    assert first.returncode == 77, first.stdout[-2500:] + first.stderr[-1500:]
    assert second.returncode == 0, second.stdout[-2500:] + second.stderr[-1500:]
    assert second.stdout.splitlines()[-1].split(" in ")[0] == "1 passed"
