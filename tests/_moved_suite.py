"""The defaults the moved suite was written against, applied to its own test files only.

The files are listed in ``moved_suite_files.txt``. Each test among them runs on the built-in default overlay, with the
fixtures of ``MOVED_SUITE_DEFAULTS`` in that order and a 120 s timeout; every other test keeps the core defaults.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NoReturn

import pytest
from django.test import override_settings

from teatree.agent_sandbox.env_scope import RUN_CONTEXT_SETTING
from teatree.backends.gitlab.approval_at_head import forget_forge_heads
from teatree.backends.issue_close import IssueCloseVerdict
from teatree.box_probe.box_probe_rows import HEALTH_DIR_SETTING
from teatree.box_probe.forge_reach_record import DIRECTORY_ENV
from teatree.config.discovery import BUILT_IN_OVERLAY, default_overlay_override
from teatree.core.admission.measured_admission import Decision
from teatree.core.backend_factory import reset_backend_caches
from teatree.core.backend_protocols import IssueOpenState
from teatree.core.merge.partial_merge import MergedPrReading
from teatree.core.overlay_loader import get_all_overlays, reset_overlay_cache
from teatree.core.runtime_host import KUBERNETES_HOST_VARIABLE
from teatree.deploy_roles import ROLE_SETTING
from teatree.forge_writer.venue import SOCKET_SETTING
from teatree.generation import GENERATION_ENV
from teatree.secret_store.factory_secrets import MOUNT_DIR_SETTING
from teatree.secret_store.secret_manager import forget_unread
from teatree.smoke.smoke_trigger import RUNNING_IMAGE_ENV
from teatree.started_tickets.evidence import Answer as ForgeAnswer
from teatree.started_tickets.evidence import Finding
from teatree.started_tickets.ticket_identity import ROOM_ENV
from teatree.task_queues import tasks_setting
from tests._cleanup_proof_kit import Scene, install_recording_git
from tests._control_store import ControlStore
from tests._e2e_suite_kit import suite_forge
from tests._factory_label_forge_kit import BILLINGAPI, FACTORY
from tests._factory_owned import MOVED_SUITE_FILES
from tests._followup_forge_kit import BOX, declare_bot_authored, declare_setting
from tests._machine_probe import pinned_capacity_inputs
from tests._real_service_guard_kit import Refusals, install_real_service_guard
from tests._routed_dispatch_kit import declare_routes
from tests._session_opt_in_kit import treat_every_session_as_opted_in, write_sitecustomize

MOVED_SUITE_MARKER = "moved_suite"
MOVED_SUITE_TIMEOUT = 120
# The former autouse fixtures in their former order; seven names now resolve to the equal core definition.
# The last one restores the task backend the suite's former settings gave it.
MOVED_SUITE_DEFAULTS = (
    "_reset_live_harness_registries",
    "_every_hook_session_opted_in",
    "_moved_hook_children_opted_in",
    "_no_forge_head_reused_across_tests",
    "_the_box_is_named_vm_box",
    "_the_factory_repos_are_bot_authored",
    "_every_test_runs_in_a_kubernetes_pod",
    "_no_running_image_named",
    "_every_ticket_may_start",
    "_admin_card_channel_set",
    "no_real_services",
    "no_secret_fallback_reported_by_another_test",
    "no_cached_backend_left_by_another_test",
    "no_pending_send_audit_left_by_another_test",
    "no_measured_peril_left_by_another_test",
    "no_decoy_in_the_real_home",
    "no_live_model",
    "no_connect_retries",
    "no_retry_pause",
    "fresh_recovery_cadence",
    "no_ambient_box_settings",
    "empty_workspaces_root",
    "unread_forge_evidence",
    "_mcp_calls_come_from_an_admin",
    "tasks_land_in_the_database",
)
# Core autouse fixtures a moved test sets up before its defaults, so their teardown sees the defaults already undone.
CORE_FIXTURES_FIRST = ("_no_thread_outlives_its_test", "isolated_test_process_env", "_clear_backend_caches")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        relative = item.path.relative_to(config.rootpath) if item.path.is_relative_to(config.rootpath) else None
        if relative is not None and relative.as_posix() in MOVED_SUITE_FILES:
            item.add_marker(MOVED_SUITE_MARKER)
            if item.get_closest_marker("timeout") is None:
                item.add_marker(pytest.mark.timeout(MOVED_SUITE_TIMEOUT))


@pytest.fixture(autouse=True)
def _moved_suite_defaults(request: pytest.FixtureRequest) -> Iterator[None]:
    if request.node.get_closest_marker(MOVED_SUITE_MARKER) is None:
        yield
        return
    for name in CORE_FIXTURES_FIRST:
        request.getfixturevalue(name)
    with built_in_overlay():
        # The first discovery re-runs django.setup(); done here, its logging reset precedes the test's caplog.
        get_all_overlays()
        for name in MOVED_SUITE_DEFAULTS:
            request.getfixturevalue(name)
        yield


@contextmanager
def built_in_overlay() -> Iterator[None]:
    """Discovery answers the built-in overlay's real entry point inside the block; the overlays are read afresh after."""
    try:
        with default_overlay_override(BUILT_IN_OVERLAY.value):
            reset_overlay_cache()
            yield
    finally:
        reset_overlay_cache()


@pytest.fixture
def on_the_built_in_overlay() -> Iterator[None]:
    """Discovery answers the built-in overlay's real entry point, for a core test that reads what it declares."""
    with built_in_overlay():
        yield


@pytest.fixture(scope="session")
def _moved_suite_sitecustomize(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return write_sitecustomize(tmp_path_factory.mktemp("moved-suite-opt-in-site"))


@pytest.fixture
def _moved_hook_children_opted_in(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _moved_suite_sitecustomize: Path
) -> None:
    """A hook child of a moved test loads this opt-in patch first, so it runs the built-in default overlay."""
    treat_every_session_as_opted_in(request, monkeypatch, _moved_suite_sitecustomize)


@pytest.fixture
def _no_forge_head_reused_across_tests() -> Iterator[None]:
    forget_forge_heads()
    yield
    forget_forge_heads()


@pytest.fixture
def _the_box_is_named_vm_box(monkeypatch: pytest.MonkeyPatch) -> None:
    """The factory runs as a named box, and the VM box is the one that owns unmarked merge requests and issues."""
    declare_setting(monkeypatch, "FACTORY_INSTANCE_NAME", BOX)
    declare_setting(monkeypatch, "FACTORY_UNMARKED_OWNER", BOX)


@pytest.fixture
def _the_factory_repos_are_bot_authored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The factory this suite runs as has its bot author its own two repos; the shipped default names none."""
    declare_bot_authored(monkeypatch, frozenset({FACTORY, BILLINGAPI}))


@pytest.fixture
def tasks_land_in_the_database() -> Iterator[None]:
    """The suite ran on the production task backend: an enqueue writes the row, with its UUID, that a test reads."""
    with override_settings(TASKS=tasks_setting()):
        yield


@pytest.fixture
def _no_running_image_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test in the factory image would otherwise file the smoke run of the image it runs in."""
    monkeypatch.delenv(RUNNING_IMAGE_ENV, raising=False)


@pytest.fixture
def no_real_services(monkeypatch: pytest.MonkeyPatch) -> Iterator[Refusals]:
    """A test on this host would otherwise DM the owner, post to the factory's log channel or read a real secret."""
    refusals = install_real_service_guard(monkeypatch)
    yield refusals
    refusals.assert_none_left()


@pytest.fixture
def no_secret_fallback_reported_by_another_test() -> None:
    """A fallback is reported once per process, so each test starts as a new process would."""
    from teatree.secret_store import pass_store

    pass_store.forget_reported()


@pytest.fixture
def no_cached_backend_left_by_another_test() -> None:
    """A code host one test resolved must not answer the next test of the same worker, which would reach GitLab with it."""
    reset_backend_caches()


@pytest.fixture
def no_pending_send_audit_left_by_another_test() -> None:
    """A send audit one test remembered and never claimed must not be claimed by the next test's forge write.

    The pending list lives in this process for 60 s, but each test's database is rolled back, so the next test can
    reuse that audit's pk for another row, and its write would link to it twice.
    """
    from teatree.forge_writes import audit_link

    audit_link._pending.set(())


@pytest.fixture
def no_measured_peril_left_by_another_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """Measured admission remembers this process's last peril; one test's peril must not hold the next."""
    from teatree.core.admission import measured_runtime

    monkeypatch.setitem(measured_runtime._PROCESS_PERIL, "last", None)


@pytest.fixture
def healthy_measured_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """A complete healthy reading for a test whose task a loop creates: the loop lane refuses an unmeasured line."""
    monkeypatch.setattr(
        "teatree.core.agent_admission.read_capacity",
        lambda _running: Decision(1, "headroom", 1, hold=False, inputs=pinned_capacity_inputs()),
    )


@pytest.fixture
def no_decoy_in_the_real_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Arming the session guard plants a decoy credential file, and a test must not plant it in the real home."""
    monkeypatch.setattr("teatree.session_guard.session_guard.decoy_home", lambda: tmp_path_factory.mktemp("decoy_home"))


def _refuse_model() -> NoReturn:
    msg = "overlay tests never reach a live model: fake the turn at the seam the test is about"
    raise RuntimeError(msg)


@pytest.fixture
def no_live_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one-shot seam is the one ordinary path from factory code to a billed model."""
    monkeypatch.setattr("teatree.agents.one_shot.resolve_harness", _refuse_model)
    monkeypatch.setattr("teatree.credential_dispatch.resolve_harness", _refuse_model)


@pytest.fixture
def no_connect_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries are off by default: a back-off on the real clock fails the test; a test of the retry injects its clock."""
    monkeypatch.setenv("T3_GITLAB_HTTP_MAX_RETRIES", "0")


@pytest.fixture
def no_retry_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """A remote read or a push dry run that fails would otherwise sleep its real pause between each bounded try."""
    monkeypatch.setattr("teatree.started_tickets.stranded.READ_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr("teatree.forge_writer.rules.push.DRY_RUN_PAUSE_SECONDS", 0.0)


@pytest.fixture
def fresh_recovery_cadence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stamp shared across tests would skip a later test's prelude; interval 0 lets one test tick it repeatedly."""
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("teatree.loop.tick_recovery.RECOVERY_PRELUDE_INTERVAL_SECONDS", 0)


@pytest.fixture
def private_forge_projects(monkeypatch: pytest.MonkeyPatch) -> None:
    """A faked code host answers no visibility question, and unanswered the privacy gate reads the project as public."""
    monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda _repo, _forge: False)


_SLOT_HANDED_LOGINS = (
    "E2E_LOGIN_PASSWORD",
    "E2E_PORTAL_PASSWORD",
    "TENANTB_PORTAL_SSO_USER",
    "TENANTB_PORTAL_SSO_PASSWORD",
)


@pytest.fixture
def no_ambient_box_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The box and the running agent export settings a test would read as its own: unset them for every test."""
    forget_unread()
    for setting in (
        MOUNT_DIR_SETTING,
        SOCKET_SETTING,
        DIRECTORY_ENV,
        HEALTH_DIR_SETTING,
        ROOM_ENV,
        ROLE_SETTING,
        KUBERNETES_HOST_VARIABLE,
        RUN_CONTEXT_SETTING,
        GENERATION_ENV,
        *_SLOT_HANDED_LOGINS,
    ):
        monkeypatch.delenv(setting, raising=False)


@pytest.fixture
def empty_workspaces_root(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """The settle pass reads the checkouts under the workspaces root, so a test sees none unless it cuts its own."""
    empty = tmp_path_factory.mktemp("workspaces")
    monkeypatch.setattr("teatree.started_tickets.workspace.worktree_root", lambda **_: empty)


@pytest.fixture
def unread_forge_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    """A started ticket's evidence reads its issue (open), branches and merged body (unread) unless a test answers."""
    monkeypatch.setattr(
        "teatree.started_tickets.delivery.issue_close_verdict",
        lambda _overlay, _url: IssueCloseVerdict(state=IssueOpenState.OPEN, reason=""),
    )
    monkeypatch.setattr(
        "teatree.started_tickets.delivery.forge_finding",
        lambda _ticket: Finding("forge", ForgeAnswer.UNKNOWN, "not read in tests"),
    )
    monkeypatch.setattr(
        "teatree.started_tickets.delivery.read_merged_pr_at",
        lambda _ticket, _latest: (MergedPrReading(unreadable="not read in tests"), ""),
    )


@pytest.fixture
def threads_share_the_test_database(transactional_db: None) -> None:
    """A thread the code under test starts opens its own connection, which sees committed rows only."""


@pytest.fixture
def cold_config_store(control_store: ControlStore) -> ControlStore:
    """A dispatch reads the model windows cold; a stray empty store would answer "unreadable"."""
    declare_routes(control_store, {})
    return control_store


@pytest.fixture
def local_shared_db_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """Model an intentionally absent local DB secret unless a test overrides it."""
    monkeypatch.setattr(
        "teatree.ticket_database.shared_db_login.read_factory_secret_or_default",
        lambda _credential, default: default,
    )


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    return Scene(tmp_path, monkeypatch)


@pytest.fixture
def git_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[str]]:
    return install_recording_git(tmp_path, monkeypatch)


@pytest.fixture
def e2e_suite_forge() -> Iterator[None]:
    """The forge answers the frontend's suite files, so a deployed e2e run can read the logins it declares."""
    with suite_forge():
        yield
