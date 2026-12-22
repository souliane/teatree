"""The init role's control-database steps, run in one Python process instead of one `t3` start each."""

import json
import logging
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from io import StringIO
from typing import IO

from django.core.management import call_command
from django.db import OperationalError, connections

from teatree.boot.boot_identity_steps import settle_commit_identity_step, settle_forge_identity_step
from teatree.boot.boot_model_lane import ModelLane
from teatree.boot.commit_identity_boot import MergeAccountIdentityError
from teatree.boot.fleet_split import RETIRED_FLEET_SCOPED_LOOPS, force_off_reason, named_loops
from teatree.boot.init_step_limits import AgentStepRefusedError, AgentStepSkippedError, StepTimeoutError, bounded
from teatree.box_probe.critical_workflows import alert_broken_workflows
from teatree.config.resolution import get_effective_setting
from teatree.core.modelkit.db_retry import is_connection_failure, is_transient_lock_error
from teatree.core.models import ConfigSetting, Loop
from teatree.core.models.loop import REMOVED_LOOP_NAMES
from teatree.deployment_mode import DISABLED_LOOPS, DISABLED_LOOPS_SETTING
from teatree.operators.first_admin import FirstAdminRefusedError, bootstrap_admin, requested
from teatree.ops.models import Operator
from teatree.owner_asks.owner_ask_settings import (
    COORDINATOR_WATCH_ENABLED,
    LOOP_ENABLED,
    coordinator_watch_enabled,
    deploy_switches,
    loop_enabled,
)

logger = logging.getLogger(__name__)

PRESET_LOOPS_OFF_ENV = "FACTORY_PRESET_LOOPS_OFF"
PRESET_MODES = ("present", "afk")

#: Seeded only while the operator has not overridden the key; each value is the JSON `config_setting set` takes.
SEEDED_SETTINGS = (
    ("agent_harness", '"claude_sdk"'),
    ("provision_max_concurrency", "1"),
)
QUIESCING_KEY = "worker_quiescing"
OVERLAYS_KEY = "overlays"

#: The pauses between tries of a step against a control database another session holds locked or that is unreachable.
BUSY_PAUSES_SECONDS = (2, 4, 8, 15, 30, 30, 30, 30, 30)

#: The line the box measurement greps in `docker logs -t`; the entrypoint prints the same shape for its own steps.
STEP_LINE = "factory-init: step={name} seconds={seconds} status={status} reason={reason}"
AGENT_HOME_SUMMARY = (
    "factory-init: step=agent-home status={status} failed={failed} warnings={warnings} seconds={seconds}"
)
AGENT_HOME_FATAL = "factory-init: FATAL step={name} {cause}. Fix: {fix}"


type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None
type JsonObject = dict[str, JsonValue]


class Stage(StrEnum):
    PREPARE = "prepare"
    SECRETS = "secrets"
    MODEL_LANE = "model-lane"
    SETTLE = "settle"
    SLACK = "slack"
    AGENT_HOME = "agent-home"
    IDENTITY = "identity"
    VERIFY = "verify"


class StepStatus(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


class BootStage(StrEnum):
    """The `stage` a failed boot marker may carry (`write_boot` allows exactly these)."""

    DB = "db"
    SECRETS = "secrets"
    SEED = "seed"
    CONFIG = "config"
    SETUP = "setup"


#: What the entrypoint maps back onto BOOT_STAGE when the converge refuses.
EXIT_CODE_BY_BOOT_STAGE = {
    BootStage.DB: 71,
    BootStage.SECRETS: 72,
    BootStage.SEED: 73,
    BootStage.CONFIG: 74,
    BootStage.SETUP: 75,
}


class StepRefusedError(Exception):
    """A step that cannot be skipped did not complete; the reason is already on stderr."""


class UnusableRegistryError(Exception):
    """The stored overlays registry has no shape the Slack wiring can be merged into."""


class ConvergeError(Exception):
    def __init__(self, stage: BootStage) -> None:
        super().__init__(f"init refused at boot stage {stage}")
        self.stage = stage


@dataclass(frozen=True, slots=True)
class ConvergeSettings:
    overlay_name: str
    slack_token_ref: str
    preset_loops_off: str
    disabled_loops: str
    release: str = ""
    first_admin: tuple[str, str] = ("", "")

    @classmethod
    def from_environment(
        cls, environ: Mapping[str, str], *, overlay_name: str, slack_token_ref: str, release: str = ""
    ) -> "ConvergeSettings":
        return cls(
            overlay_name=overlay_name,
            slack_token_ref=slack_token_ref,
            preset_loops_off=environ.get(PRESET_LOOPS_OFF_ENV, ""),
            disabled_loops=",".join(DISABLED_LOOPS.listed(environ)),
            release=release,
            first_admin=requested(environ),
        )


@dataclass(frozen=True, slots=True)
class CommandResult:
    code: int
    stdout: str


@dataclass(slots=True)
class StepOutcome:
    status: StepStatus = StepStatus.OK
    reason: str = "-"

    def mark(self, status: StepStatus, reason: str) -> None:
        self.status = status
        self.reason = reason


@dataclass(frozen=True, slots=True)
class LoopEntry:
    name: str
    enabled: bool | None


def _overlay_entry(registry: object, overlay_name: str) -> JsonObject:
    if not isinstance(registry, dict):
        raise UnusableRegistryError
    entry = registry.get(overlay_name, {})
    if not isinstance(entry, dict):
        raise UnusableRegistryError
    return entry


def stored_slack_ref(registry: object, overlay_name: str) -> str:
    ref = _overlay_entry(registry, overlay_name).get("slack_token_ref")
    return ref if isinstance(ref, str) else ""


def stored_registry() -> object:
    stored, _scope = ConfigSetting.objects.get_effective_with_scope(OVERLAYS_KEY)
    registry = get_effective_setting(OVERLAYS_KEY) if stored is None else stored
    return {} if registry is None else registry


def effective_slack_ref(overlay_name: str, offered: str) -> str:
    """The Slack prefix boot, the listener wait and ``t3 slack listen`` read: the stored one, else the one offered."""
    try:
        return stored_slack_ref(stored_registry(), overlay_name) or offered
    except UnusableRegistryError:
        return offered


def merged_slack_registry(registry: object, overlay_name: str, token_ref: str) -> JsonObject | None:
    """The registry wired to Slack, or None when it is; the ref in the environment only seeds an empty row."""
    entry = _overlay_entry(registry, overlay_name)
    wiring: JsonObject = {"messaging_backend": "slack"}
    if not stored_slack_ref(registry, overlay_name):
        wiring["slack_token_ref"] = token_ref
    if all(entry.get(key) == value for key, value in wiring.items()):
        return None
    return {**registry, overlay_name: {**entry, **wiring}}


def switched_on_registry(registry: object, overlay_name: str) -> JsonObject | None:
    """The registry with the deploy's switches written on, or None when none needs a write."""
    entry = _overlay_entry(registry, overlay_name)
    missing = deploy_switches(entry)
    return {**registry, overlay_name: {**entry, **missing}} if missing else None


def exit_code(refusal: SystemExit) -> int:
    if refusal.code is None:
        return 0
    return refusal.code if isinstance(refusal.code, int) else 1


class BootConverge:
    def __init__(self, settings: ConvergeSettings, *, out: IO[str], err: IO[str]) -> None:
        self.settings = settings
        self.out = out
        self.err = err
        self._outcomes: list[tuple[str, StepOutcome]] = []

    def run(self, stages: Sequence[Stage]) -> None:
        steps = {
            Stage.PREPARE: self._prepare,
            Stage.SECRETS: self._secrets,
            Stage.MODEL_LANE: self._model_lane,
            Stage.SETTLE: self._settle,
            Stage.SLACK: self._slack,
            Stage.AGENT_HOME: self._agent_home,
            Stage.IDENTITY: self._identity,
            Stage.VERIFY: self._verify,
        }
        for stage in stages:
            with self._timed(f"converge-{stage}"):
                steps[stage]()

    # --- stages ---------------------------------------------------------------------------------

    def _prepare(self) -> None:
        self._hard(BootStage.DB, "migrate", self._migrate)
        if self.settings.first_admin[0]:
            self._soft("first-admin", self._register_first_admin)
        self._soft("merge-pool", self._give_merge_pool_to_only_admin)

    def _secrets(self) -> None:
        self._hard(BootStage.SECRETS, "forge-auth", self._forge_auth)
        self._soft("learn-projects", self._learn_projects)

    def _model_lane(self) -> None:
        self._hard(BootStage.DB, "model-lane", self._print_model_lane)

    def _print_model_lane(self) -> None:
        lane = ModelLane.read(self.settings.overlay_name)
        for line in lane.lines():
            self._say(line)

    def _settle(self) -> None:
        self._hard(BootStage.SEED, "seed-loops", self._seed_loops)
        self._soft("seed-settings", self._seed_settings)
        self._soft("quiescing", self._clear_quiescing)
        self._slack()
        self._soft("owner-asks-on", self._switch_owner_asks_on)
        self._soft("loop-presets", self._apply_loop_presets)
        # Soft here: the admin must start whatever it says, and the worker runs this stage again before it commits.
        self._soft("commit-identity", self._commit_identity)
        self._soft("self-forge-identities", partial(settle_forge_identity_step, self._say, self._complain))
        self._hard(BootStage.CONFIG, "fleet-split", self._split_fleet)

    def _verify(self) -> None:
        action = partial(alert_broken_workflows, self.err, release=self.settings.release)
        self._soft("critical-workflows", action)

    def _identity(self) -> None:
        self._hard(BootStage.CONFIG, "commit-identity", self._commit_identity)

    def _commit_identity(self) -> None:
        try:
            settle_commit_identity_step(self._say, self._complain)
        except MergeAccountIdentityError as refused:
            raise StepRefusedError from refused

    def _slack(self) -> None:
        self._soft("slack-wiring", self._wire_slack)
        self._soft("slack-dm-channels", self._open_dm_channels)

    def _open_dm_channels(self) -> None:
        from teatree.boot.agent_home import open_slack_dm_channels

        open_slack_dm_channels(self._say)

    def _agent_home(self) -> None:
        from teatree.boot.agent_home import AGENT_STEPS, AgentHome

        started = time.monotonic()
        self._outcomes = []
        home = AgentHome(echo=self._say)
        try:
            for step in AGENT_STEPS:
                action = bounded(
                    step.name,
                    partial(step.action, home),
                    seconds=step.timeout_seconds,
                    network=step.network,
                    complain=self._complain,
                )
                if not step.mandatory:
                    self._soft(step.name, action)
                    continue
                try:
                    self._hard(BootStage.SETUP, step.name, action)
                except ConvergeError:
                    cause = self._outcomes[-1][1].reason
                    self._complain(AGENT_HOME_FATAL.format(name=step.name, cause=cause, fix=step.fix))
                    raise
        finally:
            failed = [name for name, outcome in self._outcomes if outcome.status is StepStatus.FAIL]
            warnings = sum(outcome.status is StepStatus.WARN for _name, outcome in self._outcomes)
            summary = AGENT_HOME_SUMMARY.format(
                status="failed" if failed else "ready",
                failed=",".join(failed) or "-",
                warnings=warnings,
                seconds=f"{time.monotonic() - started:.1f}",
            )
            self._say(summary)

    # --- steps init cannot go on without ---------------------------------------------------------

    def _migrate(self) -> None:
        self._require(self._run("db", "migrate"))

    def _register_first_admin(self) -> None:
        handle, slack_id = self.settings.first_admin
        try:
            self._say(bootstrap_admin(handle, slack_id=slack_id))
        except FirstAdminRefusedError as refusal:
            self._complain(str(refusal))
            raise StepRefusedError from refusal

    def _give_merge_pool_to_only_admin(self) -> None:
        if given := Operator.objects.give_merge_pool_to_only_admin():
            self._say(given)

    def _forge_auth(self) -> None:
        self._require(self._run("factory_secrets", "forge-auth"))

    def _seed_loops(self) -> None:
        if self._run("seed_loops") != 0:
            self._complain(
                "factory-init: FATAL 't3 teatree db seed-loops' failed - without the shipped modes and schedules the "
                "box holds only the migration's 'offline' mode and boots into holiday mode with every loop off. "
                "Fix the error above and re-run the deploy."
            )
            raise StepRefusedError

    def _shipped_loops(self, variable: str, raw: str) -> list[str]:
        named = named_loops(raw)
        for loop in (name for name in named if name in REMOVED_LOOP_NAMES):
            self._say(f"entrypoint: {variable} names {loop}, which teatree no longer ships; skipped")
        return [loop for loop in named if loop not in REMOVED_LOOP_NAMES]

    def _split_fleet(self) -> None:
        requested = self._shipped_loops(DISABLED_LOOPS_SETTING, self.settings.disabled_loops)
        listing = self._loop_listing()
        if not listing:
            self._complain(
                "entrypoint: could not read the registered loops ('t3 loop list --json' failed or was empty) - "
                "confirm the 't3 teatree db seed-loops' step above succeeded and re-run the deploy"
            )
            raise StepRefusedError
        registered = [entry.name for entry in listing]
        for loop in requested:
            if loop not in registered:
                self._complain(
                    f"entrypoint: FACTORY_DISABLED_LOOPS names an unknown loop '{loop}' - valid loops are: "
                    f"{' '.join(registered)} - fix the value in the instance's configuration and re-run the deploy"
                )
                raise StepRefusedError
        held_off = {entry.name for entry in listing if entry.enabled is False}
        for loop in RETIRED_FLEET_SCOPED_LOOPS:
            if loop not in requested and loop in held_off and self._set_by_this_policy(loop):
                self._override(
                    loop,
                    "clear",
                    f"FACTORY_DISABLED_LOOPS no longer names {loop}, so its own force-off goes",
                )
        for loop in requested:
            if loop not in held_off:
                self._override(loop, "off", force_off_reason(loop))

    @staticmethod
    def _set_by_this_policy(loop: str) -> bool:
        return Loop.objects.filter(name=loop, override_reason=force_off_reason(loop)).exists()

    def _override(self, loop: str, state: str, reason: str) -> None:
        if self._run("loop_state", "override", loop, state, reason=reason) != 0:
            self._complain(
                f"entrypoint: 't3 loop override {loop} {state}' FAILED - the DB-backed loop control plane is "
                "unreachable; confirm 't3 teatree db migrate' succeeded above and re-run the deploy"
            )
            raise StepRefusedError

    @staticmethod
    def _require(code: int) -> None:
        if code != 0:
            raise StepRefusedError

    # --- steps that warn and let init go on ------------------------------------------------------

    def _learn_projects(self) -> None:
        if self._run("factory_secrets", "learn-projects") != 0:
            self._complain(
                "factory-init: WARN could not learn the numeric ids of the GitLab projects "
                "('t3 teatree factory_secrets learn-projects' failed); a read by numeric id keeps the client's token "
                "until the next deploy"
            )

    def _seed_settings(self) -> None:
        for key, value in SEEDED_SETTINGS:
            if self._operator_owns(key):
                self.out.write(f"factory-init: {key} already set (operator override preserved) - skipping\n")
            elif self._run("config_setting", "set", key, value) != 0:
                self._complain(
                    f"factory-init: WARNING could not seed '{key}' - the vendored core refused the key "
                    "(renamed or retired upstream). The box converges on the core default for it; "
                    "drop or rename that seed in src/teatree/boot/boot_converge.py."
                )

    def _operator_owns(self, key: str) -> bool:
        read = self._read("config_setting", "get", key, stderr=StringIO())
        return read.code == 0 and "source: db" in read.stdout

    def _clear_quiescing(self) -> None:
        if self._run("config_setting", "set", QUIESCING_KEY, "false") != 0:
            self._complain(
                "factory-init: WARNING could not clear worker_quiescing - the worker may stay quiesced and admit no "
                "new work; clear it with 't3 teatree config_setting set worker_quiescing false' and check "
                "'t3 worker status'."
            )

    def _wire_slack(self) -> None:
        settings = self.settings
        ref = effective_slack_ref(settings.overlay_name, settings.slack_token_ref)
        if self._read("factory_secrets", "has", f"{ref}-bot").code != 0:
            self.out.write(
                "factory-init: no factory Slack bot token stored - leaving messaging_backend as-is (Slack-silent)\n"
            )
            return
        try:
            merged = merged_slack_registry(stored_registry(), settings.overlay_name, settings.slack_token_ref)
        except UnusableRegistryError:
            self._complain(
                "factory-init: skipping overlays Slack wiring: the stored overlays registry is not an object with an "
                f"object entry for {settings.overlay_name}; registry left unchanged"
            )
            return
        if merged is None:
            self.out.write(f"factory-init: overlays.{settings.overlay_name} Slack ref already set - preserving\n")
        elif self._run("config_setting", "set", OVERLAYS_KEY, json.dumps(merged, allow_nan=False)) != 0:
            self._complain("factory-init: could not write overlays Slack wiring - skipping")
        else:
            wired = f"overlays.{settings.overlay_name} Slack to the factory bot (slack_token_ref={ref})"
            self.out.write(f"factory-init: wired {wired}\n")

    def _switch_owner_asks_on(self) -> None:
        name = self.settings.overlay_name
        try:
            merged = switched_on_registry(stored_registry(), name)
        except UnusableRegistryError:
            self._complain(
                f"factory-init: WARN overlays.{name} is not an object; the owner-ask switches were not written"
            )
            merged = None
        if merged is not None and self._run("config_setting", "set", OVERLAYS_KEY, json.dumps(merged)) != 0:
            self._complain("factory-init: WARN could not write the owner-ask switches (the reason is above)")
        read_back = {LOOP_ENABLED: loop_enabled(), COORDINATOR_WATCH_ENABLED: coordinator_watch_enabled()}
        self._say("factory-init: read back " + " ".join(f"{key}={on}" for key, on in read_back.items()))
        for key in (key for key, on in read_back.items() if not on):
            self._complain(f"factory-init: WARN {key} is off: the deploy could not write it on in overlays.{name}")

    def _apply_loop_presets(self) -> None:
        if not self.settings.preset_loops_off:
            return
        listing = self._loop_listing()
        if not listing:
            self._complain(
                "factory-init: WARN could not read registered loops; skipping preset edits until the next init"
            )
            return
        registered = [entry.name for entry in listing]
        edits: list[str] = []
        for loop in self._shipped_loops(PRESET_LOOPS_OFF_ENV, self.settings.preset_loops_off):
            if loop in registered:
                edits += ["--set", f"{loop}=off"]
            else:
                self._complain(f"factory-init: WARN FACTORY_PRESET_LOOPS_OFF names unknown loop '{loop}'; skipping it")
        if not edits:
            return
        for mode in PRESET_MODES:
            if self._run("loop_preset", "edit", mode, *edits) != 0:
                self._complain(
                    f"factory-init: WARN could not edit loop preset '{mode}'; "
                    "continuing init and retrying on the next deploy"
                )

    # --- plumbing ---------------------------------------------------------------------------------

    def _loop_listing(self) -> list[LoopEntry] | None:
        listing = self._read("loop_list", json_output=True)
        if listing.code != 0:
            return None
        try:
            return [
                LoopEntry(name=entry["name"], enabled=entry["enabled"])
                for entry in json.loads(listing.stdout)["mini_loops"]
            ]
        except (json.JSONDecodeError, KeyError, TypeError):
            return None

    def _run(self, name: str, *arguments: str, **options: str | bool) -> int:
        """Run a management command in this process, its output going straight to the init log."""
        try:
            call_command(name, *arguments, stdout=self.out, stderr=self.err, **options)
        except SystemExit as refusal:
            return exit_code(refusal)
        return 0

    def _read(self, name: str, *arguments: str, stderr: IO[str] | None = None, **options: str | bool) -> CommandResult:
        """Run a management command whose output is a value to parse, not a line for the log."""
        captured = StringIO()
        try:
            call_command(name, *arguments, stdout=captured, stderr=stderr or self.err, **options)
        except SystemExit as refusal:
            return CommandResult(exit_code(refusal), captured.getvalue())
        return CommandResult(0, captured.getvalue())

    def _complain(self, message: str) -> None:
        self.err.write(f"{message}\n")

    def _say(self, message: str) -> None:
        self.out.write(f"{message}\n")

    def _hard(self, stage: BootStage, name: str, action: Callable[[], None]) -> None:
        with self._timed(name) as outcome:
            try:
                self._retrying_busy(action)
            except AgentStepSkippedError as skipped:
                outcome.mark(StepStatus.SKIP, skipped.reason)
            except (StepRefusedError, AgentStepRefusedError) as refusal:
                outcome.mark(StepStatus.FAIL, "refused")
                raise ConvergeError(stage) from refusal
            except StepTimeoutError as late:
                outcome.mark(StepStatus.FAIL, "timeout")
                raise ConvergeError(stage) from late
            except Exception as crash:
                outcome.mark(StepStatus.FAIL, "crashed")
                logger.exception("factory-init: step %s crashed", name)
                raise ConvergeError(stage) from crash

    def _soft(self, name: str, action: Callable[[], None]) -> None:
        with self._timed(name) as outcome:
            try:
                self._retrying_busy(action)
            except AgentStepSkippedError as skipped:
                outcome.mark(StepStatus.SKIP, skipped.reason)
            except (StepRefusedError, AgentStepRefusedError, StepTimeoutError) as missing:
                outcome.mark(StepStatus.WARN, "timeout" if isinstance(missing, StepTimeoutError) else "refused")
                self._complain(f"factory-init: WARN step={name} did not complete (the reason is above); init goes on")
            except Exception:
                outcome.mark(StepStatus.WARN, "crashed")
                logger.exception("factory-init: step %s crashed", name)
                self._complain(f"factory-init: WARN step={name} crashed (the traceback is above); init goes on")

    def _retrying_busy(self, action: Callable[[], None]) -> None:
        for pause in BUSY_PAUSES_SECONDS:
            try:
                action()
            except OperationalError as busy:
                if not (is_transient_lock_error(busy) or is_connection_failure(busy)):
                    raise
                self._complain(f"factory-init: the control database is busy or unreachable ({busy}); retry in {pause}s")
                connections.close_all()
                time.sleep(pause)
            else:
                return
        action()

    @contextmanager
    def _timed(self, name: str) -> Generator[StepOutcome]:
        started = time.monotonic()
        outcome = StepOutcome()
        try:
            yield outcome
        except BaseException:
            if outcome.status is not StepStatus.FAIL:
                outcome.mark(StepStatus.FAIL, "crashed")
            raise
        finally:
            seconds = f"{time.monotonic() - started:.1f}"
            line = STEP_LINE.format(name=name, seconds=seconds, status=outcome.status, reason=outcome.reason)
            self.out.write(line + "\n")
            self.out.flush()
            self._outcomes.append((name, outcome))
