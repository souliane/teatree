"""Shared fixtures for teatree script tests."""

import datetime as dt
import importlib.util
import os
import tempfile
import time
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from pytest_django import DjangoDbBlocker
from xdist.workermanage import parse_tx_spec_config

from hooks.scripts import dispatch_admission_gate, django_bootstrap, hook_budget
from teatree.agents.skill_routing import clear_route_availability_cache
from teatree.backends.forge_pool import close_forge_clients
from teatree.backends.gitlab.approval_at_head import forget_forge_heads
from teatree.config.control_database import URL_SETTING as CONTROL_DB_URL_SETTING
from teatree.config.override_read_health import note_healthy_read, reset_advisories
from teatree.config.review_cap import reset_invalid_cap_warnings
from teatree.core.admission import machine_load, measured_runtime, runtime_hooks
from teatree.core.admission.measured_admission import Decision
from teatree.core.backend_factory import reset_backend_caches
from teatree.core.cleanup.process_table import ProcessTable, report_blind_once
from teatree.core.factory import external_outcomes
from teatree.core.forge_push_refs import local_tip
from teatree.core.intake.forge_ingest_counting import INGEST_COUNTERS
from teatree.core.issue_writes.issue_origin import AUTOMATIC_ISSUES_SETTING
from teatree.core.managers_admission import RunPlaces
from teatree.core.models.operator_grant import forget_stored_grants
from teatree.core.models.types import reset_stripped_key_warnings
from teatree.core.overlay_loader import reset_overlay_cache
from teatree.core.overlays.review import RepoFixMode
from teatree.core.review.gitlab_head_pipeline import reset_unmatched_head_reports
from teatree.core.review.review_route import ReviewChannel
from teatree.core.views._webhook_persistence import reset_wake_floor
from teatree.core.worktree import occupancy
from teatree.core.worktree.branch_classification import reset_forge_probe_cache
from teatree.credential_inventory import reset_instance_credential_cache
from teatree.deployment_mode import ON
from teatree.eval.artifact_redaction import CREDENTIAL_ENV_VARS, OAUTH_POOL_ENV
from teatree.eval.cost_observation import suite_budget_from_env
from teatree.llm.credentials import Credential
from teatree.loop.overlay_followup_jobs import reset_inflight_hooks
from teatree.loop.scanners.gitlab_events import record_events_not_before
from teatree.loop.scanners.my_prs_ci import reset_ci_memo
from teatree.loops.dream import transcript_files
from teatree.loops.dream.transcript_files import TranscriptRoots
from teatree.loops.slack_inbound import reset_dm_recorders
from teatree.mcp.access import LOCAL_ADMIN, acting_as
from teatree.owner_asks import option_reading
from teatree.paths import ResolvedDataDir
from teatree.quality.durations_file import DurationsUnreadableError
from teatree.quality.pytest_resource_contract import (
    TOTAL_TEST_WORKERS_PER_CORE,
    PoolUnavailableError,
    SlotLease,
    WorkerSlotPool,
    bounded_auto_workers,
    worker_pool_root,
)
from teatree.quality.pytest_selection import SelectionContext, ci_environment_enabled, oversized_selection_refusal
from teatree.setting_prefix import RETIRED_PREFIX
from teatree.utils import ram_scope
from teatree.utils.disposable_checkout import DISPOSABLE_ROOTS_ENV
from teatree.utils.django_db.backup import _published_archive_is_readable
from teatree.utils.ram_probe import available_cpu_count
from teatree.utils.secrets import use_store
from teatree.utils.work_tree import reset_cwd_cache
from tests import _session_resource_guard
from tests._color_env import drop_color_forcing
from tests._control_store import ControlStore
from tests._data_dir_binders import isolate_data_dir_binders
from tests._factory_owned import is_factory_owned
from tests._forge_heads import fake_forge
from tests._hook_clock import HookClock
from tests._live_isolation import private_live_dir, reset_live_harness
from tests._machine_probe import (
    PINNED_ADMISSION_SEATS,
    pinned_capacity_inputs,
    pinned_disk_used_percent,
    pinned_load_and_cores,
    pinned_ram_headroom,
)
from tests._owner_channel import admin_channel_set
from tests._session_opt_in_env import select_the_core_test_overlay, treat_every_session_as_opted_in, write_sitecustomize
from tests._start_gate import start_gate_lifted_unless_real
from tests._test_home import home_under
from tests._thread_db_sentinel import ThreadDbHandleSentinel
from tests.data_dir import redirect_data_dir
from tests.factories import SHIP_HEAD
from tests.secret_memory_store import JsonFileStore, MemoryStore
from tests.teatree_backends._fake_pubsub import SUBSCRIPTION as PUBSUB_SUBSCRIPTION

# Keep a stale shell DJANGO_SETTINGS_MODULE out of any SUBPROCESS a test spawns. The
# suite's own settings are pinned by ``--ds`` in pyproject's addopts, because this pop
# lands after pytest-django has already resolved the module and so never stopped an
# ambient value winning here.
os.environ.pop("DJANGO_SETTINGS_MODULE", None)
# A bare CI runner sets GITHUB_ACTIONS, which the CLI reads as a colour terminal; a Docker shard never sees it.
drop_color_forcing()
# Pin T3_OVERLAY_NAME to the in-repo overlay so tests stay deterministic even
# when extra overlays are editable-installed for dogfooding. Tests
# that exercise overlay resolution override via monkeypatch.setenv/delenv.
os.environ["T3_OVERLAY_NAME"] = "t3-teatree"
#: The suite exercises the automatic issue filers; a test of the setting itself sets or removes it.
os.environ[AUTOMATIC_ISSUES_SETTING] = ON
select_the_core_test_overlay()
pytest_plugins = (
    "tests._pg_seed",
    "tests._followup_forge_kit",
    "tests._moved_suite",
    "tests._ruled_repos_kit",
    "tests.teatree_core.cleanup.db_fixture",
)
# The 10s default was sized on an idle dev box; queued behind 11 other shards a scan
# reports a broken scanner and blocks clean content. 45s clears every contended scan
# measured here, and stays under the 60s per-test `timeout` so a hang still fails loud.


@pytest.fixture(scope="session")
def _session_opt_in_sitecustomize(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return write_sitecustomize(tmp_path_factory.mktemp("session-opt-in-site"))


@pytest.fixture(autouse=True)
def _every_hook_session_opted_in(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _session_opt_in_sitecustomize: Path
) -> None:
    treat_every_session_as_opted_in(request, monkeypatch, _session_opt_in_sitecustomize)


@pytest.fixture
def core_docs_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from teatree.eval import skill_command_validity

    every_doc = skill_command_validity._iter_repo_docs
    monkeypatch.setattr(
        skill_command_validity,
        "_iter_repo_docs",
        lambda root: (md for md in every_doc(root) if not is_factory_owned(md)),
    )


@pytest.fixture(autouse=True)
def _admin_card_channel_set() -> Iterator[None]:
    """The factory runs with its admin card channel set, so every admin card here goes to a fake one."""
    with admin_channel_set():
        yield


@pytest.fixture(autouse=True)
def _every_test_runs_in_a_kubernetes_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker and the loop tick start only in a pod, so a test runs as one unless it removes the variable.

    A pod of no role, whatever the machine exports: a test enters the control plane with ``tests._control_plane``.
    """
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.delenv("FACTORY_ROLE", raising=False)


@pytest.fixture(autouse=True)
def _no_image_generation_leaks_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test runs against its checkout, so the generation an image bakes into the host process never reaches it."""
    monkeypatch.delenv("FACTORY_GENERATION", raising=False)


@pytest.fixture(autouse=True)
def _no_retired_setting_name_leaks_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shell or bench that still exports a retired name would stop every start check the tests run."""
    for name in [name for name in os.environ if name.startswith(RETIRED_PREFIX)]:
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _forge_heads_are_faked() -> Iterator[None]:
    """The reaction judge reads merge request heads from a fake forge, never the network or an earlier test's answer."""
    forget_forge_heads()
    with fake_forge():
        yield
    forget_forge_heads()


@pytest.fixture(autouse=True)
def _faked_forge_and_chat_answers_are_final(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing faked answer would back off on the real clock, which the guard refuses."""
    monkeypatch.setenv("T3_SLACK_HTTP_MAX_RETRIES", "0")
    monkeypatch.setenv("T3_GITLAB_HTTP_MAX_RETRIES", "0")


@pytest.fixture(autouse=True)
def _no_ambient_model_access(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test host reaches no model until a test says how, whatever its developer exported or its run pod carries."""
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_idle_window_in_existing_tests() -> Iterator[None]:
    with patch("teatree.agents.runner.idle_policy_for", return_value=None):
        yield


# Guard against import-time side effects in script modules that call _init.init()
# at module import. Route HOME/T3_WORKSPACE_DIR to a disposable temp sandbox.
_IMPORT_SANDBOX = tempfile.TemporaryDirectory(prefix="teatree-tests-import-")
_IMPORT_HOME = Path(_IMPORT_SANDBOX.name) / "home"
_IMPORT_WORKSPACE = _IMPORT_HOME / "workspace"
_IMPORT_WORKSPACE.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("HOME", str(_IMPORT_HOME))
os.environ.setdefault("T3_WORKSPACE_DIR", str(_IMPORT_WORKSPACE))


# Config-source controls. Stripping these would defeat reproducing the CI
# default-branch condition locally: the CI image's git defaults to ``master``,
# so a fixture that assumes ``main`` exits 128. ``GIT_CONFIG_NOSYSTEM=1`` forces
# git's compiled-in ``master`` default on a dev box whose system/global config
# bakes in ``main``. These do not carry the parent
# repo's index/worktree the way the hook vars below do, so they are safe to keep.
_GIT_CONFIG_SOURCE_VARS = frozenset(
    {"GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"},
)


def _strip_git_hook_env() -> None:
    """Strip GIT_* env vars inherited from pre-commit hooks.

    When pytest runs as a prek/pre-commit hook via ``git commit -a``, git sets
    ``GIT_INDEX_FILE`` to ``.git/index.lock``. Hook subprocesses inherit this,
    so any git operation in a test (e.g. ``git init`` in a temp dir) corrupts
    the parent repo's index. Stripping the hook ``GIT_*`` vars at session start
    prevents this. See https://github.com/j178/prek/issues/1786.

    Config-source controls (``GIT_CONFIG_NOSYSTEM`` and friends) are preserved
    so the CI default-branch condition is reproducible locally.
    """
    for var in list(os.environ):
        if var.startswith("GIT_") and var not in _GIT_CONFIG_SOURCE_VARS:
            del os.environ[var]


_strip_git_hook_env()


@pytest.fixture
def clean_guard_rails() -> Iterator[None]:
    """Answer the ship-seam guard-rail ratchet with an unchanged inventory, so a test needs no git ref to exist."""
    with patch("teatree.core.gates.guard_rail_ratchet_gate._inventories", return_value=({}, {})):
        yield


def _readable_tip(*, repo: str, ref: str) -> str:
    return local_tip(repo=repo, ref=ref) or SHIP_HEAD


@pytest.fixture
def readable_ship_tree() -> Iterator[None]:
    """Answer the ship and CLEAR gates' git evidence reads with a clean tree, for a fixture worktree git cannot read."""
    with (
        patch("teatree.utils.git.head_sha", return_value=SHIP_HEAD),
        patch("teatree.core.runners.ship.local_tip", side_effect=_readable_tip),
        patch("teatree.utils.git.branch_diff", return_value=""),
        patch("teatree.core.gates.guard_rail_ratchet_gate._inventories", return_value=({}, {})),
        patch("teatree.visual_qa.changed_files", return_value=[]),
        patch("teatree.utils.git.changed_files", return_value=[]),
        patch("teatree.core.management.commands._clear_preflight.resolve_clear_changed_files", return_value=[]),
        patch("teatree.core.management.commands._clear_preflight.resolve_clear_deleted_files", return_value=[]),
        patch(
            "teatree.core.management.commands._ship.gates.require_current_branch",
            return_value={"error": None, "hint": None},
        ),
    ):
        yield


@pytest.fixture
def passed_change_checks() -> Iterator[None]:
    """Answer a ship's checks of the change as passed, for a test of another step; budget, debt and claim stay real."""
    with patch("teatree.core.management.commands._ship.checks._judged", return_value=[]):
        yield


@pytest.fixture
def self_reviewed_ship_head() -> Iterator[None]:
    """Answer the self-review and the ship checks as passed, before an MR opens and on a push, for another concern."""
    with (
        patch("teatree.core.models.self_review.SelfReview.owed_before_open", return_value=""),
        patch("teatree.core.management.commands._ensure_pr._self_review_deferral", return_value=None),
        patch("teatree.core.push.opening_wait._ship_checks_wait", return_value=""),
    ):
        yield


_WORKER_SLOT_LEASE = pytest.StashKey[SlotLease]()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--teatree-selected-full", action="store_true", help="Run a declared whole-suite or curated large selection"
    )


def pytest_xdist_auto_num_workers(config: pytest.Config) -> int:
    """Resolve a bare ``-n auto`` to one worker unless the run opts in explicitly."""
    return bounded_auto_workers(explicit=os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS"))


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Refuse a non-sharded whole-tree local run, then lease its xdist workers from the host-wide pool."""
    config = session.config
    if hasattr(config, "workerinput"):
        return
    sharded = bool(getattr(config.option, "splits", 0) and getattr(config.option, "group", 0)) or bool(
        os.environ.get("CI_NODE_TOTAL") and os.environ.get("CI_NODE_INDEX")
    )
    tach_active = bool(getattr(config.option, "tach", False))
    try:
        refusal = oversized_selection_refusal(
            config.args,
            context=SelectionContext(
                root=config.rootpath,
                sharded=sharded,
                tach_active=tach_active,
                full_selected=bool(config.getoption("teatree_selected_full")),
                invocation_dir=config.invocation_params.dir,
                in_ci=ci_environment_enabled(os.environ.get("CI")),
            ),
        )
    except DurationsUnreadableError as exc:
        raise pytest.UsageError(str(exc)) from exc
    if refusal:
        raise pytest.UsageError(refusal)
    distributed = config.getoption("dist", "no") != "no" and not config.option.collectonly
    if not distributed:
        return
    tx = parse_tx_spec_config(config)
    pool = WorkerSlotPool(worker_pool_root(), capacity=available_cpu_count() * TOTAL_TEST_WORKERS_PER_CORE)
    try:
        lease = pool.session_lease(len(tx))
    except PoolUnavailableError as exc:
        msg = f"{exc}; set FACTORY_PYTEST_WORKER_POOL_ROOT to a directory every pytest on this host shares"
        raise pytest.UsageError(msg) from exc
    config.stash[_WORKER_SLOT_LEASE] = lease
    config.option.tx = tx[: lease.workers]
    if isinstance(config.option.numprocesses, int) and config.option.numprocesses > 0:
        config.option.numprocesses = lease.workers


def pytest_unconfigure(config: pytest.Config) -> None:
    if hasattr(config, "workerinput"):
        return
    lease = config.stash.get(_WORKER_SLOT_LEASE, None)
    if lease is not None:
        lease.release()


def load_script(name: str) -> types.ModuleType:
    """Dynamically load a teatree script as a module for testing."""
    p = Path(__file__).resolve().parent.parent / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_mod", p)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_ok(stdout: str = "", stderr: str = "", returncode: int = 0) -> MagicMock:
    """Create a MagicMock simulating a successful subprocess.run result."""
    return MagicMock(stdout=stdout, stderr=stderr, returncode=returncode)


@pytest.fixture
def pg_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set standard Postgres env vars for testing."""
    monkeypatch.setenv("POSTGRES_HOST", "localhost")
    monkeypatch.setenv("POSTGRES_USER", "testuser")
    monkeypatch.setenv("POSTGRES_PASSWORD", "testpass")


#: A fixed instant, deliberately mid-cycle, for every billing-cycle-scoped assertion.
#: A cycle-scoped reader filters ``started_at >= cycle_start(localdate())``, so a test
#: that stamps its attempt from the wall clock and then lets the reader re-read the
#: clock silently loses the attempt whenever the local date rolls onto a cycle start
#: between the two reads — an order-dependent failure, which hit whichever test was on
#: the clock at that second. ``test_pinned_clock_sits_well_inside_its_cycle`` keeps this
#: value away from either boundary.
CYCLE_MIDPOINT = dt.datetime(2026, 6, 10, 12, 0, tzinfo=dt.UTC)


@pytest.fixture
def pinned_clock() -> Iterator[dt.datetime]:
    """Pin ``timezone.now`` (and therefore ``localdate``) to :data:`CYCLE_MIDPOINT`."""
    with patch("django.utils.timezone.now", return_value=CYCLE_MIDPOINT):
        yield CYCLE_MIDPOINT


@pytest.fixture(autouse=True)
def _repo_mode_fixes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "teatree.core.cleanup.reap_pre_gates.resolve_repo_fix_mode", lambda *_args, **_kwargs: RepoFixMode.FIX
    )


@pytest.fixture(autouse=True)
def _clear_backend_caches(request: pytest.FixtureRequest) -> Iterator[None]:
    close_forge_clients()
    reset_backend_caches()
    reset_overlay_cache()
    forget_stored_grants()
    reset_instance_credential_cache()
    with use_store(None if request.node.get_closest_marker("real_secret_store") else MemoryStore()):
        yield
    close_forge_clients()
    reset_backend_caches()
    reset_overlay_cache()
    forget_stored_grants()
    reset_instance_credential_cache()


@pytest.fixture(autouse=True)
def transcript_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TranscriptRoots:
    """Point every transcript root at this test's temp dir: the sweeps delete from them, and HOME is the real one."""
    sandbox = tmp_path / "transcript-roots"
    roots = TranscriptRoots(
        projects_dir=sandbox / "claude-projects",
        task_output_roots=(sandbox / "task-output",),
    )
    monkeypatch.setattr(TranscriptRoots, "default", classmethod(lambda _cls: roots))
    monkeypatch.setattr(transcript_files, "TASK_OUTPUT_TMP_BASES", (str(sandbox / "tmp"), str(sandbox / "var-tmp")))
    return roots


@pytest.fixture
def file_secret_store(_clear_backend_caches: None) -> Iterator[None]:
    """The harness seeds ``JsonFileStore`` through ``$FACTORY_TEST_SECRET_FILE``."""
    with use_store(JsonFileStore()):
        yield


@pytest.fixture(autouse=True)
def _reset_ingest_counters() -> Iterator[None]:
    INGEST_COUNTERS.reset()
    yield
    INGEST_COUNTERS.reset()


@pytest.fixture(autouse=True, scope="session")
def _gitlab_events_subscription_first_pulled_long_ago() -> None:
    record_events_not_before(PUBSUB_SUBSCRIPTION, dt.datetime(2020, 1, 1, tzinfo=dt.UTC))


@pytest.fixture(autouse=True)
def _reset_loop_wake_floor() -> Iterator[None]:
    reset_wake_floor()
    yield
    reset_wake_floor()


@pytest.fixture(autouse=True)
def _reset_recent_admin_posts() -> Iterator[None]:
    from teatree.core.owner_dm.admin_post_contract import reset_recent_posts

    reset_recent_posts()
    yield
    reset_recent_posts()


@pytest.fixture(autouse=True)
def fresh_turn_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """One test's failed option turn would otherwise hold back every later turn in the same worker."""
    monkeypatch.setattr(
        option_reading, "turn_cooldown", option_reading.TurnCooldown(option_reading.TURN_COOLDOWN_SECONDS)
    )


@pytest.fixture(autouse=True)
def _reset_route_availability_cache() -> Iterator[None]:
    clear_route_availability_cache()
    yield
    clear_route_availability_cache()


@pytest.fixture(scope="session", autouse=True)
def _private_live_dir() -> Iterator[None]:
    with private_live_dir():
        yield


@pytest.fixture(autouse=True)
def _reset_live_harness_registries() -> Iterator[None]:
    reset_live_harness()
    yield
    reset_live_harness()


@pytest.fixture(autouse=True)
def _reset_config_read_advisories() -> Iterator[None]:
    reset_advisories()
    yield
    reset_advisories()


@pytest.fixture(autouse=True)
def _reset_stripped_key_warnings() -> Iterator[None]:
    """The undeclared-key warning is once-per-process, so a leaked pair silences a later test's."""
    reset_stripped_key_warnings()
    yield
    reset_stripped_key_warnings()


@pytest.fixture(autouse=True)
def _reset_invalid_cap_warnings() -> Iterator[None]:
    """The invalid review-cap warning is once per value, so a leaked value silences a later test's."""
    reset_invalid_cap_warnings()
    yield
    reset_invalid_cap_warnings()


@pytest.fixture(autouse=True)
def _reset_declaration_caches() -> Iterator[None]:
    """Drop the process-memoised repo declarations so one test's config never answers another's."""
    reset_ci_memo()
    reset_unmatched_head_reports()
    reset_forge_probe_cache()
    note_healthy_read.cache_clear()
    yield
    reset_ci_memo()
    reset_unmatched_head_reports()
    reset_forge_probe_cache()
    note_healthy_read.cache_clear()


@pytest.fixture(autouse=True)
def _reset_archive_verdicts() -> Iterator[None]:
    """A remembered archive verdict is keyed by path and file identity, which a recycled tmp path can repeat."""
    _published_archive_is_readable.cache_clear()
    yield
    _published_archive_is_readable.cache_clear()


@pytest.fixture(autouse=True)
def _reset_blind_reports() -> Iterator[None]:
    """Let each test see the once-per-process blind report fire, so one test's refusal never silences another's."""
    report_blind_once.cache_clear()
    yield
    report_blind_once.cache_clear()


@pytest.fixture(autouse=True)
def _ticket_checks_answer_at_once(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The check before asking reads no forge and its run says "start it" at once, unless a test runs it for real."""
    if request.node.get_closest_marker("real_ticket_assessment"):
        return
    from teatree.core.intake import ticket_assessment, ticket_assessment_facts
    from teatree.core.models.ticket_wanted_record import WantedVerdict, record_verdict

    def answered(ticket: Any, *, key: str, facts: object) -> None:
        record_verdict(ticket, WantedVerdict(verdict="WORK", still_needed="yes", key=key))

    no_forge = types.SimpleNamespace(get_code_host_for_url=lambda _overlay, _url: None)
    monkeypatch.setattr(ticket_assessment_facts, "get_backend_provider", lambda: no_forge)
    monkeypatch.setattr(ticket_assessment, "_dispatch", answered)


@pytest.fixture(autouse=True)
def _reset_suite_budget() -> Iterator[None]:
    """Give every test a fresh suite budget, so one test's spend never exhausts another's cap."""
    suite_budget_from_env.cache_clear()
    yield
    suite_budget_from_env.cache_clear()


@pytest.fixture(autouse=True)
def _pin_machine_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the admission governor off THIS box — its free memory, its load, its cores, its root disk.

    ``read_machine_signal`` reads the first three, and every admission verdict is derived from
    them, so an unpinned suite reds tests that never mention machine capacity: a host
    under memory pressure brakes at ``RAM_BRAKE_FLOOR_GB``, and a 2-vCPU runner's WRITE ceiling of 1 refuses
    every second concurrent claim. A root disk at ``DEFAULT_DISK_CRIT_PERCENT`` holds
    ``precheck_budget`` and the provision gate the same way. A test that cares about a reading
    patches the same seam in its own body, which lands after this fixture and therefore wins.
    """
    monkeypatch.setattr(ram_scope, "read_ram_headroom", pinned_ram_headroom)
    monkeypatch.setattr(machine_load, "read_load_and_cores", pinned_load_and_cores)
    monkeypatch.setattr("teatree.loop.self_improve.budget.read_disk_used_percent", pinned_disk_used_percent)
    monkeypatch.setattr("teatree.core.gates.provision_admission_gate.read_disk_used_percent", pinned_disk_used_percent)


@pytest.fixture(autouse=True)
def _pin_measured_admission(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep measured admission off the persisted state of THIS box: a healthy host with ``PINNED_ADMISSION_SEATS``.

    Without a fresh persisted decision the measured count is one nominal seat, so any test that dispatches
    more than one task at a time would measure the runner instead of the claim. A test that cares about a
    count or a peril patches the same seam in its own body, which lands after this fixture and therefore wins.
    """
    if request.node.get_closest_marker("real_measured_admission"):
        return
    monkeypatch.setattr(runtime_hooks.hooks, "capacity", lambda: RunPlaces(PINNED_ADMISSION_SEATS))
    monkeypatch.setattr(
        measured_runtime,
        "_fresh_state",
        lambda now: {
            "count": PINNED_ADMISSION_SEATS,
            "decided_at": now,
            "reason": "pinned healthy host",
            "inputs": pinned_capacity_inputs(),
        },
    )
    monkeypatch.setitem(measured_runtime._PROCESS_PERIL, "last", None)

    def healthy_host(_running: int) -> Decision:
        return Decision(
            PINNED_ADMISSION_SEATS,
            "pinned healthy host",
            PINNED_ADMISSION_SEATS,
            hold=False,
            inputs=pinned_capacity_inputs(),
        )

    monkeypatch.setattr(measured_runtime, "read_capacity", healthy_host)
    monkeypatch.setattr("teatree.core.agent_admission.read_capacity", healthy_host)


@pytest.fixture
def hook_clock(monkeypatch: pytest.MonkeyPatch) -> HookClock:
    """The hook budget on a fake clock that starts at 0 and moves only when the test moves it."""
    clock = HookClock()
    monkeypatch.setattr(hook_budget, "time", clock)
    monkeypatch.setattr(hook_budget, "_STARTED_AT", 0.0)
    return clock


@pytest.fixture(autouse=True)
def _fresh_hook_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test's hook budget afresh, as a new hook process would.

    ``hook_budget`` measures the hook timeout from its import: the process start in a real
    hook, but minutes stale in a long-lived xdist worker, where a late test found it spent.
    """
    monkeypatch.setattr(hook_budget, "_STARTED_AT", time.monotonic())


@pytest.fixture(autouse=True)
def _inert_ambient_process_table() -> Iterator[None]:
    """Point the scratch sweep's VENUE process table at nothing, so an UNPINNED test is inert.

    ``resolve_scratch_sweep`` otherwise hands the sweep the machine's live
    ``/proc``, which makes a sweep test's verdict a property of whatever else is
    running: green in a container with no ``systemd --user``, red on a systemd
    host. A non-existent root fails the probe closed everywhere, so a test that
    forgot to pin fails deterministically instead of drifting by venue. Tests that
    MEAN to sweep pin their own table with ``tests._procfs.pinned_venue_proc``.
    """
    from teatree.core.retention import scratch

    with patch.object(scratch, "_VENUE_PROC", Path("/nonexistent-process-table-pin-your-own")):
        yield


@pytest.fixture(autouse=True)
def _empty_checkout_process_table() -> Iterator[None]:
    """Give the checkout exit an empty, usable host table, so no run reads the live ``/proc``.

    CI's container has no ``/host-proc``, so the unpinned read is unusable there. Tests about
    the table pin their own.
    """
    empty = ProcessTable(frozenset(), "/proc")
    with patch.object(occupancy, "read_process_table", return_value=empty):
        yield


@pytest.fixture(autouse=True)
def _restore_django_settings_module() -> Iterator[None]:
    """Revert any ``DJANGO_SETTINGS_MODULE`` an in-process CLI test set process-globally.

    A test that invokes a ``t3`` typer command in-process (``ensure_django()``) sets
    ``DJANGO_SETTINGS_MODULE`` in ``os.environ`` and never restores it, leaking a value
    a LATER test's subprocess then inherits — the order-dependent shard/shuffle class this
    leak sentinel catches. Restore-only (snapshot-and-put-back, never touching the
    value at setup) so a well-behaved test is unaffected and only the leak is reverted.
    """
    before = os.environ.get("DJANGO_SETTINGS_MODULE")
    yield
    if before is None:
        os.environ.pop("DJANGO_SETTINGS_MODULE", None)
    else:
        os.environ["DJANGO_SETTINGS_MODULE"] = before


@pytest.fixture(autouse=True)
def _hook_orm_probe_reads_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report a readable control DB: the probe's real query would hit pytest-django's DB blocker.

    A test of the probe itself overrides this fixture by name.
    """
    monkeypatch.setattr(django_bootstrap, "_probe_orm", lambda: ("ok", "control", None))


@pytest.fixture
def admission_governor_admits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the admission read a PreToolUse chain over an ``Agent``/``Task`` dispatch reaches; it queries the DB."""
    monkeypatch.setattr(dispatch_admission_gate, "_denied_reason", lambda *, apply_ceiling, session_id="": None)


@pytest.fixture(autouse=True)
def _reset_overlay_followup_hook_cache() -> Iterator[None]:
    reset_inflight_hooks()
    yield
    reset_inflight_hooks()


@pytest.fixture(autouse=True)
def _reset_forge_pr_budget_memo() -> Iterator[None]:
    """Reset the pk-keyed forge PR-budget memo around every test.

    ``pr_budget_forge._forge_cache`` is keyed on ``(ticket.pk, repo)``. Under
    sqlite ``TestCase`` rollback, rowids recycle, so a stale entry from an earlier
    test collides with a later test's fresh ticket and returns a bogus cached forge
    PR set — the 'green locally, red under a shard' pollution the budget-test
    classes were reactively patching in their own setUp. Resetting universally here
    is the durable fix for the whole pk-keyed-cache class.
    """
    from teatree.core.gates.pr_budget_forge import reset_forge_pr_budget_cache

    reset_forge_pr_budget_cache()
    yield
    reset_forge_pr_budget_cache()


@pytest.fixture(autouse=True)
def _reset_claim_driving_registry() -> Iterator[None]:
    """Reset the pk-keyed claim-liveness registry around every test.

    ``claim_liveness._driving`` holds the task pks this process is executing. Under sqlite
    ``TestCase`` rollback rowids recycle, so a leaked entry makes a later test's fresh task
    read as still-executing and the sweep withholds the reap that test asserts it takes.
    """
    from teatree.core.claim_liveness import reset_driving_registry

    reset_driving_registry()
    yield
    reset_driving_registry()


@pytest.fixture(autouse=True)
def _reset_log_throttle() -> Iterator[None]:
    """Reset the process-local log-throttle memo around every test.

    ``throttled_log._last_warned`` records the last-``warning`` monotonic time per
    key. A leaked entry demotes a later test's throttled warning to ``debug``, so a
    test asserting the warning fires flakes by order. Its own reset helper is
    documented test-only; wire it into the roster so no individual test must
    remember to call it.
    """
    from teatree.utils.throttled_log import reset_throttle

    reset_throttle()
    yield
    reset_throttle()


@pytest.fixture(autouse=True)
def _reset_work_tree_cwd_cache() -> Iterator[None]:
    """Drop the cwd → work-tree memo around every test.

    ``work_tree._tree_for`` memoises ``git rev-parse --show-toplevel`` per directory —
    correct for a real hook run, which is one process with one cwd. A test process runs
    many such runs and creates and destroys git repositories between them, so a leaked
    entry re-roots a later test's staged names against a tree that has since changed.
    """
    reset_cwd_cache()
    yield
    reset_cwd_cache()


@pytest.fixture(autouse=True)
def _reset_slack_dm_recorders() -> Iterator[None]:
    """Drop the per-overlay Slack DM recorders around every test.

    Each recorder holds the backend ``messaging_from_overlay`` resolved and the bot
    identity probed through it, so it survives the ``_clear_backend_caches`` reset it
    is derived from and answers a later test's overlay with the earlier test's backend.
    """
    reset_dm_recorders()
    yield
    reset_dm_recorders()


@pytest.fixture(autouse=True)
def _isolate_credential_values() -> Iterator[None]:
    """Scope every resolved or exported credential to the test that produced it.

    The eval artifact redactor reads the named credential env vars and the process-wide
    registry of resolved values, redacting each at any length. ``Credential.export``
    writes ``os.environ`` directly, so without this a short fake such as ``"sub"`` left
    behind by one test would silently rewrite a later test's report.
    """
    names = (*CREDENTIAL_ENV_VARS, OAUTH_POOL_ENV)
    saved = {name: os.environ.get(name) for name in names}
    Credential.forget_resolved()
    yield
    Credential.forget_resolved()
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@pytest.fixture(autouse=True)
def _reset_ssh_alias_cache() -> Iterator[None]:
    from teatree.hooks._ssh_alias import reset_ssh_alias_cache

    reset_ssh_alias_cache()
    yield
    reset_ssh_alias_cache()


@pytest.fixture(autouse=True)
def _reset_quote_blocklist_cache() -> Iterator[None]:
    """Reset the quote-scanner compiled-blocklist memo around every test.

    ``quote_scanner._BLOCKLIST_CACHE`` memoises compiled blocklist patterns keyed
    by resolved path and validated by ``(mtime_ns, size)``. A test that rewrites a
    blocklist at the same resolved path within one mtime tick at an identical size
    would otherwise read the earlier generation's patterns; clearing it here keeps
    one test's blocklist from leaking into another.
    """
    from teatree.hooks.quote_scanner import reset_blocklist_cache

    reset_blocklist_cache()
    yield
    reset_blocklist_cache()


@pytest.fixture(autouse=True)
def _reset_resolved_data_dir_cache() -> Iterator[None]:
    """Reset the per-process resolved-data-dir memo around every test."""
    ResolvedDataDir.reset_cache()
    yield
    ResolvedDataDir.reset_cache()


@pytest.fixture(autouse=True)
def _reset_seed_defaults_cache() -> Iterator[None]:
    """Reset the shipped seed-table parse memo around every test.

    ``seed_defaults._cache`` memoises the parsed ``defaults.toml`` for the loop / mode /
    schedule seeds, and both the seed loaders and the ``config_setting import`` classifier
    read it. Tests re-point ``DEFAULTS_TOML`` at a fixture, so a parse that outlived its
    test would classify a later import against the wrong shipped table.
    """
    from teatree.config.seed_defaults import reset_seed_defaults_cache

    reset_seed_defaults_cache()
    yield
    reset_seed_defaults_cache()


@pytest.fixture(autouse=True)
def _isolate_scope_cache() -> Iterator[None]:
    """Reset the process-singleton token-scope cache with a no-op banner sink.

    The cache persists for the loop-process lifetime, so without a per-test reset a
    ``missing_scope`` recorded in one test would short-circuit a later test's call,
    and its default banner sink would reach the DB-backed ``notify_user`` from a
    non-``django_db`` unit test. A no-op notifier keeps pure transport tests pure;
    tests that assert on the banner inject their own recorder.
    """
    import teatree.core.intake.scope_cache as _scope_cache

    _scope_cache._CACHE = _scope_cache.ScopeCache(notifier=lambda *_a, **_k: True)
    yield
    _scope_cache._CACHE = None


@pytest.fixture(autouse=True)
def _unset_review_skill_by_default() -> Iterator[None]:
    """Load no configured per-PR review skill unless a test opts in; a developer's own setting must not leak in."""
    from unittest.mock import patch

    with patch("teatree.agents.review_skills.configured_review_skill", return_value=""):
        yield


@pytest.fixture(autouse=True)
def _schema_readiness_current_by_default(request: pytest.FixtureRequest) -> Iterator[None]:
    """Pin the claim-admission gate to CURRENT unless a test opts in.

    The gate walks the live migration graph, which ``pytest --no-migrations`` leaves
    unrecorded while building the schema straight from the models — every claim would
    then read BEHIND and refuse. Stubbing the probe (not the verdict) also keeps the
    graph walk off every test's claim path. Tests that drive the gate re-patch
    ``pending_migrations`` inside their own scope; the two that need the REAL walk
    carry ``@pytest.mark.real_schema_readiness``.
    """
    from unittest.mock import patch

    from teatree.core.schema_readiness import invalidate_schema_readiness

    invalidate_schema_readiness()
    if "real_schema_readiness" in request.keywords:
        yield
    else:
        with patch("teatree.core.schema_readiness.pending_migrations", return_value=[]):
            yield
    invalidate_schema_readiness()


@pytest.fixture(autouse=True)
def _every_ticket_may_start(request: pytest.FixtureRequest) -> Iterator[None]:
    with start_gate_lifted_unless_real(request):
        yield


@pytest.fixture(autouse=True)
def _merge_targets_private_by_default(request: pytest.FixtureRequest) -> Iterator[None]:
    """Pass the merge-message gate's public-repo leak scan unless a test opts in.

    A merge test's body is not written to pass the public-repo scan, so every public
    target would refuse on it. The gate's AI-signature scan stays live. Tests that drive the
    leak scan carry ``@pytest.mark.real_merge_privacy_scan``.
    """
    from unittest.mock import patch

    from teatree.core.gates.privacy_gate import PrivacyGateResult

    if "real_merge_privacy_scan" in request.keywords:
        yield
        return
    with patch(
        "teatree.core.publishing.live_text.scan_outbound_text",
        side_effect=lambda *, target_repo, **_: PrivacyGateResult(target_repo=target_repo, is_public=False),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_open_peer_heads_by_default(request: pytest.FixtureRequest) -> Iterator[None]:
    """Let a merge or fix dispatch see no overlapping peer PR; ``@pytest.mark.real_open_heads`` opts out."""
    if "real_open_heads" in request.keywords:
        yield
        return
    with (
        patch("teatree.core.merge.execution.overlap_refusal", return_value=None),
        patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=None),
    ):
        yield


@pytest.fixture(autouse=True)
def _every_repository_has_a_review_channel(request: pytest.FixtureRequest) -> Iterator[None]:
    """Route reviews to one channel unless ``real_review_routes`` selects the overlay's route."""
    if "real_review_routes" in request.keywords:
        yield
        return
    with patch(
        "teatree.core.review.review_route.review_route_for_slug", return_value=ReviewChannel("review", "C_REVIEW")
    ):
        yield


@pytest.fixture(autouse=True)
def _owner_is_never_in_quiet_hours(request: pytest.FixtureRequest) -> Iterator[None]:
    """Let the owner-question drains send at any wall-clock hour; ``@pytest.mark.real_quiet_hours`` opts out."""
    if "real_quiet_hours" in request.keywords:
        yield
        return
    with patch("teatree.core.notify_question_drains.owner_quiet_at", return_value=False):
        yield


@pytest.fixture(autouse=True)
def _dream_lessons_need_no_approval(request: pytest.FixtureRequest) -> Iterator[None]:
    """Let a dream pass queue its gaps at once; ``@pytest.mark.dream_approval`` keeps the admins' digest in the way."""
    if "dream_approval" in request.keywords:
        yield
        return
    with patch("teatree.loops.dream.lesson_digest.cleared", side_effect=lambda gaps, _umbrella_url: gaps):
        yield


@pytest.fixture(autouse=True)
def _process_freshness_memo_isolated() -> Iterator[None]:
    """Drop the process-freshness memo around every test.

    The verdict is memoised per alias for 60 s and is read on the claim hot path, so a
    case that records an applied migration would otherwise leak its BEHIND verdict into
    the next test in the same xdist worker.
    """
    from teatree.core.process_freshness import invalidate_process_freshness

    invalidate_process_freshness()
    yield
    invalidate_process_freshness()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """Create a minimal workspace structure with a main repo."""
    ws = tmp_path / "workspace"
    ws.mkdir()

    repo = ws / "my-project"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "manage.py").touch()

    return ws


@pytest.fixture
def project_info():
    """Shared ProjectInfo for tests that mock GitLab API calls."""
    from lib.gitlab import ProjectInfo

    return ProjectInfo(project_id=42, path_with_namespace="org/repo", short_name="repo")


@pytest.fixture
def ticket_dir(workspace: Path) -> Path:
    """Create a ticket directory with a worktree inside the workspace."""
    td = workspace / "my-project-1234-test-fix"
    td.mkdir()

    wt = td / "my-project"
    wt.mkdir()
    # In worktrees, .git is a file (not a directory)
    (wt / ".git").write_text("gitdir: /some/path/.git/worktrees/my-project")

    return td


@pytest.fixture(autouse=True)
def _no_checkout_scan_outside_the_test(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """No pytest run may walk the real home looking for checkouts to reclaim.

    :func:`teatree.core.cleanup.checkout_registry.checkout_scan_roots` includes
    ``Path.home()`` unconditionally — correct in production, where the ad-hoc
    checkouts holding most of the reclaimable cache live there. Reached from a
    test it is two separate hazards: the walk is the runner's whole home, and the
    reapers downstream of it DELETE what they find, so a CI runner's own
    virtualenv is a candidate. Pinned to an empty directory; a test that needs
    real roots re-patches it inside its own scope, naming a tmp tree.
    """
    from unittest.mock import patch

    empty = tmp_path_factory.mktemp("no-checkouts")
    with patch("teatree.core.cleanup.checkout_registry.checkout_scan_roots", return_value=(empty,)):
        yield


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    """Clear the extension point registry between tests (legacy scripts only)."""
    try:
        from lib.registry import clear
    except ImportError:
        yield
        return
    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def _no_live_aux_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """No pytest run may reach a live model through the aux one-shot seam.

    ``evals/README.md`` states the contract — pytest is the deterministic,
    no-live-model lane; the metered lane is ``t3 eval``. The aux seam
    (:func:`teatree.agents.one_shot.run_one_shot`) is the one place production
    code calls a model on an ordinary code path rather than through an agent
    spawn, and it is reached by the inbound Slack reading, the cheap answer
    builder, and the ticket short-describer. On a developer machine, where the
    ``claude`` child EXISTS, an unpatched call would run and bill; in CI it
    would merely be slow. Neither is a test result.

    Patched at :func:`~teatree.agents.harness.resolve_harness` — the single
    module attribute every caller funnels through, whichever name they imported
    ``run_one_shot`` under. A test that wants a turn injects its own ``harness=``
    (the documented DI parameter), which bypasses this entirely.
    """

    def _refuse() -> object:
        msg = "aux one-shot model turns are disabled under pytest; inject harness= or a reader seam"
        raise RuntimeError(msg)

    monkeypatch.setattr("teatree.agents.one_shot.resolve_harness", _refuse)


def pytest_configure(config: pytest.Config) -> None:
    """Arm the cross-test thread sentinel and session resource guard.

    Always on, both for the same reason: each catches a failure that lands on a
    random bystander in a random shard, so a sentinel that has to be switched on
    could only ever be switched on after the fact. See ``tests/_thread_db_sentinel.py``
    (a worker thread that STRANDS a DB handle).
    """
    if settings.SETTINGS_MODULE != "tests.django_settings":
        message = (
            f"the suite runs only under tests.django_settings, not {settings.SETTINGS_MODULE}: "
            "an ambient DJANGO_SETTINGS_MODULE won because addopts (and its --ds) were dropped; "
            "pass --ds=tests.django_settings"
        )
        raise pytest.UsageError(message)
    config.pluginmanager.register(ThreadDbHandleSentinel(), "thread-db-handle-sentinel")
    _session_resource_guard.register(config)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Prefer django.test.TestCase for DB-heavy tests; allow @pytest.mark.django_db on classes.

    Standalone functions with @pytest.mark.django_db should be grouped into
    TestCase classes when they share setup data (setUpTestData).  Class-based
    tests may use either TestCase or @pytest.mark.django_db depending on
    whether they need pytest fixtures (monkeypatch, tmp_path).

    """
    from tests._pg_seed import select_worker_database

    for item in items:
        marker = item.get_closest_marker("django_db")
        if marker is None:
            select_worker_database(item)
            continue
        cls = getattr(item, "cls", None)
        if cls is not None:
            continue  # class-based tests may use either pattern
        pytest.fail(
            f"{item.nodeid}: Standalone @pytest.mark.django_db functions "
            f"should be grouped into a TestCase class (see souliane/teatree#98)",
            pytrace=False,
        )


# Class-local _isolate_env fixtures must not shadow the process sandbox.
@pytest.fixture(autouse=True, name="isolated_test_process_env")
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate process env so tests cannot touch host workspace/config.

    There is no config file — every setting is DB-home, read from the canonical
    ``ConfigSetting`` store (Django-side) or via the Django-free ``cold_reader``
    (pre-Django hooks). Config isolation is therefore purely about the DB the cold
    reader resolves: clearing the control database URL and setting ``T3_CONTROL_DB_DIR`` to
    a throwaway directory leaves the cold reader with no config DB, so every setting fails OPEN
    to its dataclass default. A test that needs a cold-read value uses the ``control_store``
    fixture, which seeds rows a second connection can read.
    """
    home = home_under(tmp_path)
    (home / "workspace").mkdir(exist_ok=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))
    # Keep cold readers and child interpreters on a per-test control DB directory
    # with no DB, so settings resolve to defaults without reading a host DB.
    monkeypatch.delenv(CONTROL_DB_URL_SETTING, raising=False)
    control_db_dir = tmp_path / "isolated-control-db"
    monkeypatch.setenv("T3_CONTROL_DB_DIR", str(control_db_dir))
    monkeypatch.delenv("T3_DATA_DIR", raising=False)
    isolated_data_dir = tmp_path / "isolated-data"
    redirect_data_dir(monkeypatch, isolated_data_dir)
    isolate_data_dir_binders(monkeypatch, isolated_data_dir)
    monkeypatch.delenv("T3_WORKER_HEALTH_DIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    # A review or critic dispatch exports its phase; config-writing tests must not inherit that refusal.
    monkeypatch.delenv("T3_CONFIG_WRITE_PHASE", raising=False)
    # Resolve test registry paths under the isolated HOME.
    monkeypatch.delenv("T3_LOOP_REGISTRY_DIR", raising=False)
    isolated_data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("T3_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
    monkeypatch.delenv("T3_ORIG_CWD", raising=False)
    monkeypatch.delenv("TICKET_DIR", raising=False)
    monkeypatch.delenv("WT_VARIANT", raising=False)
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    # The suite's git fixtures build their "real" checkouts under ``tmp_path``, which sits
    # under the very temp roots the reaper treats as disposable — so an obligation a test means
    # to be genuine would be refused. Pin the roots away from it; the tests that exercise
    # the shipped defaults delete this var themselves.
    monkeypatch.setenv(DISPOSABLE_ROOTS_ENV, "/nonexistent/t3-no-disposable-root")
    # Loop control is DB-only: ``review_loop_enabled`` reads the DB ``LoopState``
    # tier and no env var, so ``T3_LOOPS_DISABLED`` is inert — there is nothing
    # to isolate here (the env-inertness is pinned by
    # ``tests/teatree_loop/test_review_loop_db_only_control.py``).
    # The external-outcome measure reads the forge on any run with no fresh
    # snapshot, so an unstubbed reconciliation ledger would make a live `gh` call from
    # any test that runs it. Resolve to "no forge" here — the unmeasured state, which is
    # never scored healthy — and let the tests that exercise the read patch this back.
    monkeypatch.setattr(
        "teatree.core.factory.external_outcomes.resolve_forge",
        lambda overlay="": external_outcomes.Forge(host=None, repo_slugs=()),
    )


@pytest.fixture(scope="session")
def django_db_setup(request: pytest.FixtureRequest, django_db_setup: None, django_db_blocker: DjangoDbBlocker) -> None:
    """Migrate through pytest-django, then keep the seed rows a flushing test would otherwise take with it."""
    from tests._pg_seed import capture_seed

    with django_db_blocker.unblock():
        capture_seed(request.config)


MANAGED_CORE_SLUG = "souliane/teatree"


@pytest.fixture
def core_repo_registered(control_store: ControlStore) -> str:
    """Register the sample core repository as managed, through the DB overlay registry a deployment uses."""
    control_store.set_setting("overlays", {"core": {"workspace_repos": [MANAGED_CORE_SLUG]}})
    return MANAGED_CORE_SLUG


@pytest.fixture(autouse=True)
def _mcp_calls_come_from_an_admin() -> Iterator[None]:
    with acting_as(LOCAL_ADMIN):
        yield
