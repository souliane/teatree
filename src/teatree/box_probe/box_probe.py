"""The rows only the running worker can answer: connectors, the model credential, skills, setup, loops and CLIs.

The health pod and `t3 teatree box probe` read them. A row never carries a CLIENT library's exception text:
it can quote the request that failed, and that request carried the token.
"""

import datetime as dt
import importlib.util
import logging
import os
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path

import httpx
from django.db import DatabaseError
from django.utils import timezone

from teatree.agent_sandbox.probe import agent_sandbox_rows
from teatree.backends.http_retry import CONNECT_ERRORS, SleepFn
from teatree.backends.notion.errors import NotionError
from teatree.box_probe.box_probe_followup import followup_repos_row
from teatree.box_probe.box_probe_loops import loop_presets_row, loops_row
from teatree.box_probe.box_probe_mode import deployment_mode_row
from teatree.box_probe.box_probe_model import model_row
from teatree.box_probe.box_probe_operators import operators_row
from teatree.box_probe.box_probe_rows import HEALTH_DIR_SETTING, Row, State
from teatree.box_probe.box_probe_schema import schema_rows
from teatree.box_probe.box_probe_secrets import secrets_rows
from teatree.box_probe.box_probe_work import work_rows
from teatree.box_probe.connector_preflight import check_slack
from teatree.box_probe.critical_workflows import critical_workflow_rows
from teatree.core.backend_factory import code_host_from_overlay, notion_client_from_overlay
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.overlay_loader import get_overlay
from teatree.forge_identity.forge_auth import GITLAB_HOST
from teatree.forge_identity.probe import identity_exceptions_row
from teatree.forge_writer.probe.boundary import forge_writer_rows
from teatree.forge_writer.probe.push_reach import push_reach_row
from teatree.loops.enable_verdict import FleetAdmission, read_fleet_admission
from teatree.loops.self_improve_cycle import chain_on as self_improve_chain_on
from teatree.provisioning.declared import (
    DeclarationUnreadableError,
    project_root_for_running_code,
    skills_declared_in_apm_manifest,
)
from teatree.provisioning.probes import unprovisioned
from teatree.seam_default.credentials import FACTORY_OVERLAY, factory_pass_key, stored_gitlab_token
from teatree.skill_support.ref_validator import default_search_dirs
from teatree.utils.env import environ
from teatree.utils.exception_chain import exception_chain
from teatree.utils.run import TimeoutExpired, run_allowed_to_fail
from teatree.utils.secrets import SecretStoreError

logger = logging.getLogger(__name__)

GIT_CREDENTIAL_CHECK = "git-credential"

#: Written by the image's entrypoint when the agent-home stage fails at boot, removed when it completes.
SETUP_FAILED_MARKER = Path(".local") / "share" / "teatree" / "factory-setup-failed"
BOOT_MARKER = Path(".local") / "share" / "teatree" / "boot-latest"

_TOOLS = ("glab",)
_VERSION_TIMEOUT_SECONDS = 20
_BOOT_MARKER_MAX_BYTES = 1024
# The worker seeds the first READY head for the next cadence at startup. A transient pre-rearm
# run_after already includes the 30-minute default cadence, so a READY head
# gets five more minutes past due. A scan doing bounded forge probes can take
# longer; allow 15 minutes RUNNING before classifying its executor as stuck.
SELF_IMPROVE_PROGRESS_GRACE_SECONDS = 300
SELF_IMPROVE_RUNNING_DEADLINE_SECONDS = 900
# Cause unknown (measured: neither IPv6 first nor a resolver timeout). Each pause outlasts the client's own backoff
# inside one attempt (~3.5 s measured, default retry); the two pauses add 20 s to a probe run.
_GITLAB_ATTEMPTS = 3
_GITLAB_RETRY_PAUSE_SECONDS = 10.0

type Which = Callable[[str], str | None]
type Version = Callable[[Path], str | None]


def _current_user_retrying_connects(host: CodeHostBackend, sleep: SleepFn) -> str:
    for _ in range(_GITLAB_ATTEMPTS - 1):
        try:
            return host.current_user()
        except CONNECT_ERRORS:
            sleep(_GITLAB_RETRY_PAUSE_SECONDS)
    return host.current_user()


def _connect_cause(exc: BaseException) -> str:
    os_error = next((link for link in exception_chain(exc) if isinstance(link, OSError)), None)
    if os_error is None:
        return type(exc).__name__
    errno = f" errno {os_error.errno}" if os_error.errno is not None else ""
    return f"{type(exc).__name__}: {type(os_error).__name__}{errno}"


def gitlab_row(*, sleep: SleepFn = time.sleep) -> Row:
    host = code_host_from_overlay(FACTORY_OVERLAY)
    if host is None:
        return Row("gitlab", State.RED, "no GitLab backend resolves for the overlay")
    try:
        user = _current_user_retrying_connects(host, sleep)
    except CONNECT_ERRORS as exc:
        pause = f"{_GITLAB_RETRY_PAUSE_SECONDS:.0f} s"
        return Row(
            "gitlab",
            State.RED,
            f"GitLab unreachable after {_GITLAB_ATTEMPTS} attempts {pause} apart ({_connect_cause(exc)})",
        )
    except httpx.HTTPError as exc:
        return Row("gitlab", State.RED, f"authentication failed ({type(exc).__name__})")
    return Row("gitlab", State.OK, f"authenticated as {user}")


class GitCredentialProbe:
    """RED when a PAT is stored but git does not serve it; the answer carries the password, so it is never kept."""

    def row(self) -> Row:
        try:
            stored = stored_gitlab_token()
        except SecretStoreError:
            return self._warn("the stored GitLab PAT could not be read")
        if not stored and not factory_pass_key("gitlab_token"):
            return Row(GIT_CREDENTIAL_CHECK, State.OK, "this instance is given no GitLab login")
        if not stored:
            return self._warn("no GitLab PAT is stored, so git has no login for gitlab.com")
        try:
            served = self._password_git_serves()
        except (OSError, TimeoutExpired):
            return self._warn("git credential fill did not answer")
        if served == stored:
            return Row(GIT_CREDENTIAL_CHECK, State.OK, f"git has the stored login for {GITLAB_HOST}")
        detail = (
            f"a GitLab PAT is stored but git cannot use it: a credential helper list for {GITLAB_HOST} hides it"
            if served is None
            else f"a GitLab PAT is stored but git serves a different login for {GITLAB_HOST}"
        )
        return Row(GIT_CREDENTIAL_CHECK, State.RED, detail)

    @staticmethod
    def _warn(detail: str) -> Row:
        return Row(GIT_CREDENTIAL_CHECK, State.WARN, detail)

    @staticmethod
    def _password_git_serves() -> str | None:
        env = {key: value for key, value in environ().items() if key != "GITLAB_TOKEN"} | {"GIT_TERMINAL_PROMPT": "0"}
        answer = run_allowed_to_fail(
            ["git", "credential", "fill"],
            expected_codes=None,
            env=env,
            stdin_text=f"protocol=https\nhost={GITLAB_HOST}\n\n",
            timeout=_VERSION_TIMEOUT_SECONDS,
        )
        if answer.returncode != 0:
            return None
        return next(
            (line.removeprefix("password=") for line in answer.stdout.splitlines() if line.startswith("password=")),
            None,
        )


def slack_row() -> Row:
    if not get_overlay(FACTORY_OVERLAY).config.declares_messenger:
        return Row("slack", State.OK, "no chat set up; messages are on the dashboard")
    try:
        check_slack(FACTORY_OVERLAY)
    except RuntimeError as exc:
        return Row("slack", State.RED, str(exc))
    return Row("slack", State.OK, "auth.test ok, reaction scope granted")


def notion_row() -> Row:
    client = notion_client_from_overlay(FACTORY_OVERLAY)
    if client is None:
        return Row("notion", State.WARN, "no Notion token on this venue")
    try:
        me = client.whoami()
    except (NotionError, httpx.HTTPError) as exc:
        return Row("notion", State.RED, f"authentication failed ({type(exc).__name__})")
    return Row("notion", State.OK, f"authenticated as {me.get('name') or 'an unnamed integration'}")


def skills_row(*, home: Path) -> Row:
    root = project_root_for_running_code()
    if root is None:
        return Row("skills", State.RED, "no teatree project root, so the declared skills are unread")
    manifest = root / "apm.yml"
    try:
        declared = skills_declared_in_apm_manifest(manifest)
    except DeclarationUnreadableError as exc:
        return Row("skills", State.RED, str(exc))
    if not declared:
        return Row("skills", State.RED, f"{manifest} declares no skill, so nothing shows setup installed any")
    missing = unprovisioned(declared, search_dirs=default_search_dirs(), home=home)
    if missing:
        names = ", ".join(skill.name for skill in missing)
        return Row("skills", State.RED, f"{len(missing)} of {len(declared)} declared skill(s) not installed: {names}")
    return Row("skills", State.OK, f"{len(declared)} declared skill(s) installed")


def setup_row(*, home: Path) -> Row:
    marker = home / SETUP_FAILED_MARKER
    if marker.is_file():
        detail = "strict agent-skill setup did not complete; a dispatched agent cannot run"
        try:
            text = (home / BOOT_MARKER).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return Row("setup", State.RED, detail)
        if len(text) > _BOOT_MARKER_MAX_BYTES:
            return Row("setup", State.RED, detail)
        fields = dict(line.split("=", maxsplit=1) for line in text.splitlines() if "=" in line)
        if (
            set(fields) == {"status", "stage", "cause", "missing"}
            and fields["status"] == "failed"
            and fields["stage"] == "setup"
            and fields["cause"] in {"setup-failed", "missing-skills"}
            and re.fullmatch(r"(?:[a-zA-Z0-9_-]+(?:,[a-zA-Z0-9_-]+)*)?", fields["missing"])
        ):
            missing = f"; missing {fields['missing']}" if fields["missing"] else ""
            detail = f"strict setup failed: {fields['cause']}{missing}; a dispatched agent cannot run"
        return Row("setup", State.RED, detail)
    return Row("setup", State.OK, "t3 setup completed at the last boot")


def _self_improve_task_times() -> tuple[dt.datetime | None, dt.datetime | None]:
    """Oldest pending due time and oldest running start for the durable cheap chain."""
    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    from teatree.loops.timer_reconciler import run_self_improve

    tasks = DBTaskResult.objects.filter(task_path=run_self_improve.module_path)
    ready = (
        tasks.filter(status=TaskResultStatus.READY).order_by("run_after").values_list("run_after", flat=True).first()
    )
    running = (
        tasks.filter(status=TaskResultStatus.RUNNING)
        .order_by("started_at")
        .values_list("started_at", flat=True)
        .first()
    )
    return ready, running


def _self_improve_last_outcome(health_dir: Path) -> str | None:
    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    from teatree.loops.timer_reconciler import run_self_improve

    try:
        booted_at = dt.datetime.fromtimestamp((health_dir / "boot-latest").stat().st_mtime, tz=dt.UTC)
    except OSError:
        return None  # The setup probe separately reports a missing boot marker.
    rows = (
        DBTaskResult.objects.filter(
            task_path=run_self_improve.module_path,
            status__in=(TaskResultStatus.FAILED, TaskResultStatus.SUCCESSFUL),
            started_at__gte=booted_at,
            finished_at__gte=booted_at,
        )
        .order_by("-finished_at")
        .values_list("status", "return_value")[:5]
    )
    for status, result in rows:
        if status == TaskResultStatus.FAILED:
            outcome = "failed"
        elif not isinstance(result, dict):
            outcome = "invalid"
        elif result.get("deduped") == 1 or result.get("off") == 1:
            continue
        elif result.get("error") == 1:
            outcome = "error"
        elif result.get("skipped") == 1:
            outcome = "skipped"
        else:
            degraded = result.get("degraded", 0)
            if not isinstance(degraded, int) or isinstance(degraded, bool) or degraded < 0:
                outcome = "invalid"
            elif degraded > 0:
                outcome = "degraded"
            else:
                outcome = None if result.get("ran") == 1 else "invalid"
        return outcome
    return None


def _worker_start_recent(*, now: dt.datetime, health_dir: Path) -> bool:
    """Bound restart grace by the init generation, not each worker crash-loop."""
    try:
        worker_age = now.timestamp() - (health_dir / "worker.pid").stat().st_mtime
        boot_age = now.timestamp() - (health_dir / "boot-latest").stat().st_mtime
    except OSError:
        return False
    return all(0 <= age <= SELF_IMPROVE_PROGRESS_GRACE_SECONDS for age in (worker_age, boot_age))


def _missing_self_improve_row(*, now: dt.datetime, health_dir: Path) -> Row:
    if _worker_start_recent(now=now, health_dir=health_dir):
        return Row("self_improve", State.WARN, "worker is starting; no self-improve successor yet")
    return Row("self_improve", State.RED, "unattended self-improve successor is missing")


def _recovering_or_red(*, now: dt.datetime, health_dir: Path, warning: str, failure: str) -> Row:
    if _worker_start_recent(now=now, health_dir=health_dir):
        return Row("self_improve", State.WARN, warning)
    return Row("self_improve", State.RED, failure)


def _ready_self_improve_row(
    *, ready: dt.datetime, running: dt.datetime | None, now: dt.datetime, health_dir: Path
) -> Row:
    if running is not None and (now - running).total_seconds() > SELF_IMPROVE_RUNNING_DEADLINE_SECONDS:
        return _recovering_or_red(
            now=now,
            health_dir=health_dir,
            warning="worker restarted; old RUNNING task is awaiting recovery",
            failure="unattended self-improve task is stuck RUNNING past 15 minutes",
        )
    if (now - ready).total_seconds() > SELF_IMPROVE_PROGRESS_GRACE_SECONDS:
        return _recovering_or_red(
            now=now,
            health_dir=health_dir,
            warning="worker restarted; overdue successor is awaiting drain",
            failure="unattended self-improve successor is overdue past grace",
        )
    return Row("self_improve", State.OK, "unattended self-improve READY successor is within grace")


def _self_improve_progress_row(
    *, ready: dt.datetime | None, running: dt.datetime | None, now: dt.datetime, health_dir: Path
) -> Row:
    if ready is not None:
        return _ready_self_improve_row(ready=ready, running=running, now=now, health_dir=health_dir)
    if running is not None:
        if (now - running).total_seconds() > SELF_IMPROVE_PROGRESS_GRACE_SECONDS:
            return _recovering_or_red(
                now=now,
                health_dir=health_dir,
                warning="worker restarted; old RUNNING task is awaiting re-arm",
                failure="RUNNING task did not re-arm a READY successor within five minutes",
            )
        return Row("self_improve", State.WARN, "unattended self-improve task is RUNNING before successor re-arm")
    return _missing_self_improve_row(now=now, health_dir=health_dir)


def _self_improve_outcome_row(last_outcome: str | None, progress: Row) -> Row:
    if progress.state is State.RED:
        return progress
    if last_outcome == "skipped":
        return Row("self_improve", State.WARN, "unattended self-improve cycle intentionally skipped; successor present")
    if last_outcome:
        state = State.WARN if last_outcome == "degraded" else State.RED
        detail = (
            "unattended self-improve last scan had unknown sources"
            if last_outcome == "degraded"
            else f"unattended self-improve last scan failed ({last_outcome})"
        )
        return Row("self_improve", state, detail)
    return progress


def self_improve_row() -> Row:
    """Detect a stuck unattended repair chain without a new heartbeat or service."""
    if not self_improve_chain_on():
        return Row("self_improve", State.OK, "the unattended self-improve chain is switched off on this deployment")
    health_dir = os.environ.get(HEALTH_DIR_SETTING, "")
    if not health_dir:
        return Row("self_improve", State.WARN, "deployed worker health state is not configured on this venue")
    admission = read_fleet_admission()
    if admission is FleetAdmission.UNREADABLE:
        return Row("self_improve", State.RED, "fleet control state is unreadable")
    try:
        ready, running = _self_improve_task_times()
        last_outcome = _self_improve_last_outcome(Path(health_dir))
    except DatabaseError:
        return Row("self_improve", State.RED, "unattended self-improve task state is unreadable")
    if admission is FleetAdmission.NONE:
        return Row("self_improve", State.WARN, "fleet intentionally admits no loops; repair progress is paused")
    progress = _self_improve_progress_row(ready=ready, running=running, now=timezone.now(), health_dir=Path(health_dir))
    return _self_improve_outcome_row(last_outcome, progress)


def _version(path: Path) -> str | None:
    try:
        answer = run_allowed_to_fail([str(path), "--version"], expected_codes=None, timeout=_VERSION_TIMEOUT_SECONDS)
    except (OSError, TimeoutExpired):
        return None
    lines = answer.stdout.strip().splitlines()
    return lines[0] if answer.returncode == 0 and lines else None


def _bundled_claude() -> Path | None:
    spec = importlib.util.find_spec("claude_agent_sdk")
    if spec is None or spec.origin is None:
        return None
    path = Path(spec.origin).parent / "_bundled" / "claude"
    return path if path.is_file() else None


def _cli_row(name: str, path: Path | None, version: Version) -> Row:
    answer = version(path) if path is not None else None
    if answer:
        return Row(f"cli:{name}", State.OK, answer)
    return Row(f"cli:{name}", State.WARN, "did not answer --version")


def cli_rows(*, bundled: Path | None, which: Which = shutil.which, version: Version = _version) -> list[Row]:
    rows = []
    for name in ("claude", *_TOOLS):
        found = which(name)
        rows.append(_cli_row(name, Path(found), version) if found else Row(f"cli:{name}", State.WARN, "not on PATH"))
    bundled_row = (
        _cli_row("claude-bundled", bundled, version)
        if bundled is not None
        else Row("cli:claude-bundled", State.WARN, "no bundled CLI in this install")
    )
    rows.insert(1, bundled_row)
    return rows


def collect(*, home: Path) -> list[Row]:
    return [
        gitlab_row(),
        followup_repos_row(),
        identity_exceptions_row(),
        GitCredentialProbe().row(),
        *forge_writer_rows(),
        push_reach_row(),
        *agent_sandbox_rows(),
        slack_row(),
        notion_row(),
        model_row(),
        *secrets_rows(),
        skills_row(home=home),
        setup_row(home=home),
        loops_row(),
        loop_presets_row(),
        *schema_rows(),
        operators_row(),
        *critical_workflow_rows(),
        self_improve_row(),
        deployment_mode_row(),
        *work_rows(),
        *cli_rows(bundled=_bundled_claude()),
    ]
