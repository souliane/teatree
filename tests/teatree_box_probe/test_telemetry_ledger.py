import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar
from unittest.mock import patch

from django.db import DEFAULT_DB_ALIAS, connections
from django.test import TestCase
from django.utils import timezone

from teatree import path_helpers
from teatree.box_probe import telemetry_ledger
from teatree.box_probe.telemetry_ledger import leaks_into_live_spans
from teatree.config.control_database import URL_SETTING
from teatree.core.models import PendingChatInjection
from teatree.core.telemetry import admission, admission_schema
from teatree.core.telemetry.admission import checked_factory_observations
from teatree.loop.self_improve.budget import BudgetVerdict
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport
from teatree.loop.self_improve.schedule import Tier, run_tier
from teatree.utils.hook_registry import loop_registry_dir
from tests._control_store import provision_control_store
from tests._database_url import database_url_of

_FACTORY_ISSUE = "teatree.core.telemetry.admission.LocalSpanRecorder.record_factory_issue"
_LIFECYCLE_EVENT = "teatree.core.telemetry.admission.LocalSpanRecorder.record_lifecycle_event"
_FACTORY_KINDS = "teatree.core.telemetry.admission_schema._FACTORY_KINDS"


def _report(*, detector: str, kind: object) -> DetectorReport:
    return DetectorReport(
        detector=detector,
        dedup_key=f"{detector}::ledger-probe",
        state_hash="ledger-probe",
        severity="warn",
        max_rung=ActionRung.STATUSLINE,
        summary="ledger probe",
        payload={"kind": kind, "cause": "unknown"},
    )


class _StuckDispatch:
    name: ClassVar[str] = "dispatch_gap"
    tier: ClassVar[str] = "cheap"
    severity: ClassVar[str] = "warn"
    max_rung: ClassVar[str] = ActionRung.STATUSLINE
    auto_fix: ClassVar[bool] = False
    always_on: ClassVar[bool] = True

    def detect(self) -> list[DetectorReport]:
        return [_report(detector=self.name, kind="dispatch_gap")]


class LiveFolderCase(TestCase):
    def setUp(self) -> None:
        self.live = Path(self.enterContext(TemporaryDirectory()))
        self.otel = self.live / "otel"
        self.enterContext(patch.dict(os.environ, {"T3_LOOP_REGISTRY_DIR": str(self.live)}))
        self.enterContext(patch.object(path_helpers.PathHelpers, "true_canonical_data_dir", return_value=self.live))
        self.enterContext(patch.object(telemetry_ledger, "_LIVE_LOOP_REGISTRY_DIR", loop_registry_dir()))

    @contextmanager
    def the_live_ledger(self) -> Iterator[None]:
        with patch.dict(os.environ, {URL_SETTING: provision_control_store().url}):
            yield

    def emit_factory_issue(self) -> None:
        run_tier(Tier.CHEAP, budget=BudgetVerdict.allow(), detectors=[_StuckDispatch()])

    def emit_lifecycle_event(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            assert PendingChatInjection.record(channel="D1", slack_ts="100.1", text="ping") is not None

    def spans(self, prefix: str, *, folder: Path | None = None) -> list[dict]:
        return [
            json.loads(line)
            for file in (folder or self.otel).glob(f"{prefix}-*.jsonl")
            for line in file.read_text(encoding="utf-8").splitlines()
        ]


class TestAForeignLedgerWritesNothingIntoTheLiveFolder(LiveFolderCase):
    def test_xdg_live_folder_refuses_replay_spans(self) -> None:
        xdg = Path(self.enterContext(TemporaryDirectory()))
        live_otel = xdg / "teatree" / "otel"
        with (
            patch.dict(os.environ, {"T3_LOOP_REGISTRY_DIR": "", "XDG_DATA_HOME": str(xdg)}),
            patch.object(telemetry_ledger, "_LIVE_LOOP_REGISTRY_DIR", xdg / "teatree"),
        ):
            assert loop_registry_dir() / "otel" == live_otel
            self.emit_factory_issue()
            self.emit_lifecycle_event()

        assert self.spans("factory", folder=live_otel) == []
        assert self.spans("lifecycle", folder=live_otel) == []

    def test_registry_override_live_folder_refuses_replay_spans(self) -> None:
        default_home = Path(self.enterContext(TemporaryDirectory())) / "teatree"
        with (
            patch.object(path_helpers.PathHelpers, "true_canonical_data_dir", return_value=default_home),
            patch.object(telemetry_ledger, "_LIVE_LOOP_REGISTRY_DIR", loop_registry_dir()),
        ):
            assert loop_registry_dir() == self.live
            self.emit_factory_issue()
            self.emit_lifecycle_event()

        assert self.spans("factory") == []
        assert self.spans("lifecycle") == []

    def test_a_control_db_url_naming_another_database_cannot_relabel_the_replay_ledger_as_live(self) -> None:
        another = database_url_of(connections[DEFAULT_DB_ALIAS].settings_dict, "another_ledger")
        with patch.dict(os.environ, {URL_SETTING: another}):
            self.emit_factory_issue()
            self.emit_lifecycle_event()

        assert self.spans("factory") == []
        assert self.spans("lifecycle") == []

    def test_a_factory_issue_never_reaches_the_live_folder(self) -> None:
        self.emit_factory_issue()

        assert self.spans("factory") == []

    def test_a_lifecycle_event_never_reaches_the_live_folder(self) -> None:
        self.emit_lifecycle_event()

        assert self.spans("lifecycle") == []

    def alias_of_the_live_folder(self) -> Path:
        alias = Path(self.enterContext(TemporaryDirectory())) / "alias"
        alias.symlink_to(self.live)
        return alias

    def test_the_live_folder_is_recognised_through_a_symlinked_registry_dir(self) -> None:
        with patch.dict(os.environ, {"T3_LOOP_REGISTRY_DIR": str(self.alias_of_the_live_folder())}):
            self.emit_factory_issue()
            self.emit_lifecycle_event()

        assert self.spans("factory") == []
        assert self.spans("lifecycle") == []

    def test_the_live_folder_is_recognised_through_a_symlinked_data_dir(self) -> None:
        with patch.object(
            path_helpers.PathHelpers, "true_canonical_data_dir", return_value=self.alias_of_the_live_folder()
        ):
            self.emit_factory_issue()
            self.emit_lifecycle_event()

        assert self.spans("factory") == []
        assert self.spans("lifecycle") == []


class TestTheOtherWritersAreUnchanged(LiveFolderCase):
    def test_xdg_live_folder_accepts_live_ledger_spans(self) -> None:
        xdg = Path(self.enterContext(TemporaryDirectory()))
        live_otel = xdg / "teatree" / "otel"
        with (
            patch.dict(os.environ, {"T3_LOOP_REGISTRY_DIR": "", "XDG_DATA_HOME": str(xdg)}),
            patch.object(telemetry_ledger, "_LIVE_LOOP_REGISTRY_DIR", xdg / "teatree"),
            self.the_live_ledger(),
        ):
            assert loop_registry_dir() / "otel" == live_otel
            self.emit_factory_issue()
            self.emit_lifecycle_event()

        assert len(self.spans("factory", folder=live_otel)) == 1
        assert len(self.spans("lifecycle", folder=live_otel)) == 1

    def test_registry_override_live_folder_accepts_live_ledger_spans(self) -> None:
        default_home = Path(self.enterContext(TemporaryDirectory())) / "teatree"
        with (
            patch.object(path_helpers.PathHelpers, "true_canonical_data_dir", return_value=default_home),
            patch.object(telemetry_ledger, "_LIVE_LOOP_REGISTRY_DIR", loop_registry_dir()),
            self.the_live_ledger(),
        ):
            assert loop_registry_dir() == self.live
            self.emit_factory_issue()
            self.emit_lifecycle_event()

        assert len(self.spans("factory")) == 1
        assert len(self.spans("lifecycle")) == 1

    def test_a_url_naming_the_live_database_with_other_credentials_is_the_live_ledger(self) -> None:
        settings = connections[DEFAULT_DB_ALIAS].settings_dict
        other_login = database_url_of({**settings, "USER": "another_role", "PASSWORD": "another_secret"})
        with patch.dict(os.environ, {URL_SETTING: other_login}):
            assert leaks_into_live_spans(self.otel) is False

    def test_the_live_ledger_still_writes_its_issue_and_its_event(self) -> None:
        with self.the_live_ledger():
            self.emit_factory_issue()
            self.emit_lifecycle_event()

        assert len(self.spans("factory")) == 1
        assert len(self.spans("lifecycle")) == 1

    def test_a_sandbox_folder_still_takes_a_foreign_ledgers_spans(self) -> None:
        sandbox = Path(self.enterContext(TemporaryDirectory()))

        with patch.dict(os.environ, {"T3_LOOP_REGISTRY_DIR": str(sandbox)}):
            self.emit_factory_issue()
            self.emit_lifecycle_event()

        assert len(self.spans("factory", folder=sandbox / "otel")) == 1
        assert len(self.spans("lifecycle", folder=sandbox / "otel")) == 1
        assert self.spans("factory") == []


class TestAnIssueKeepsItsDetectorName(LiveFolderCase):
    def emit_wedge_incident(self) -> None:
        with self.the_live_ledger():
            admission.record_factory_issue(_report(detector="lifecycle_incident", kind="repair_phase_wedge"))

    def test_the_reader_accepts_the_span_under_the_detector_name(self) -> None:
        self.emit_wedge_incident()

        observed = checked_factory_observations(directory=self.otel, now=timezone.now())

        assert [row["kind"] for row in observed.rows] == ["lifecycle_incident"]

    def test_a_payload_kind_the_reader_allows_wins_over_the_detector_name(self) -> None:
        with self.the_live_ledger():
            admission.record_factory_issue(_report(detector="pressure_incident", kind="cgroup_probe_inert"))

        assert [row["kind"] for row in self.spans("factory")] == ["cgroup_probe_inert"]

    def test_a_payload_kind_that_is_not_text_still_emits_under_the_detector_name(self) -> None:
        with self.the_live_ledger():
            admission.record_factory_issue(_report(detector="dispatch_gap", kind=["not", "text"]))

        assert [row["kind"] for row in self.spans("factory")] == ["dispatch_gap"]


class TestBootApplication:
    def test_writer_and_reader_share_the_extended_allowlist(self) -> None:
        assert admission._FACTORY_KINDS is admission_schema._FACTORY_KINDS
        assert {"lifecycle_incident", "skill_assurance_gap"} <= admission_schema._FACTORY_KINDS
