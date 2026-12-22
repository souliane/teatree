"""`t3 teatree box names`: the names stored in box rows, each set against what the running code knows."""

import json
from contextlib import ExitStack
from io import StringIO
from typing import TypedDict
from unittest.mock import patch

from django.core.management import call_command
from django.db import OperationalError, connections
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django_tasks_db.models import DBTaskResult

from teatree.core.models import ConfigSetting, Loop, LoopState, Session, Ticket, Worktree
from teatree.loops.registry import iter_loops
from teatree.loops.timer_reconciler import run_self_improve
from teatree.seam_default.credentials import FACTORY_OVERLAY

GONE_LOOP = "retired_loop_for_the_names_test"
GONE_TASK = "teatree.ops.gone_module.gone_task"
NOT_A_TASK = "teatree.box_probe.box_names.snapshot"
GONE_OVERLAY = "gone-overlay"


class ListedName(TypedDict):
    name: str
    rows: int
    known: bool


class ListedKind(TypedDict):
    kind: str
    names: list[ListedName]
    unreadable: str


def _names() -> dict[str, ListedKind]:
    out = StringIO()
    call_command("box", "names", "--json", stdout=out)
    return {kind["kind"]: kind for kind in json.loads(out.getvalue())}


def _unknown(listed: dict[str, ListedKind]) -> set[tuple[str, str, int]]:
    return {
        (kind, name["name"], name["rows"])
        for kind, entry in listed.items()
        for name in entry["names"]
        if not name["known"]
    }


class TestTheNamesSnapshot(TestCase):
    databases = "__all__"
    known_loop: str
    unknown_before_seeding: set[tuple[str, str, int]]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.unknown_before_seeding = _unknown(_names())
        known_loop = iter_loops()[0].name
        Loop.objects.get_or_create(name=known_loop, defaults={"script": "run", "delay_seconds": 60})
        Loop.objects.create(name=GONE_LOOP, script="run", delay_seconds=60)
        LoopState.objects.create(name=GONE_LOOP)
        ConfigSetting.objects.create(key="no_such_setting_key", value=True)
        ConfigSetting.objects.create(scope=GONE_OVERLAY, key="notion_token_pass_key", value="notion/integration-token")
        ConfigSetting.objects.create(
            scope=FACTORY_OVERLAY, key="notion_token_pass_key", value="notion/integration-token"
        )
        ConfigSetting.objects.update_or_create(scope="", key="default_mode", defaults={"value": "present"})
        for path in (run_self_improve.module_path, GONE_TASK, GONE_TASK, NOT_A_TASK):
            DBTaskResult.objects.create(task_path=path, args_kwargs={"args": [], "kwargs": {}})
        gone = Ticket.objects.create(issue_url="https://example.com/issues/1", overlay=GONE_OVERLAY)
        Ticket.objects.create(issue_url="https://example.com/issues/2", overlay=FACTORY_OVERLAY)
        Session.objects.create(ticket=gone)
        Worktree.objects.create(
            overlay=GONE_OVERLAY, ticket=gone, repo_path="example-factory", branch="b", db_name="wt"
        )
        cls.known_loop = known_loop

    def test_exactly_the_names_the_running_code_does_not_know_are_flagged(self) -> None:
        listed = _names()

        assert _unknown(listed) - self.unknown_before_seeding == {
            ("loop", GONE_LOOP, 2),
            ("setting", "no_such_setting_key", 1),
            ("setting", f"{GONE_OVERLAY}:notion_token_pass_key", 1),
            ("task", GONE_TASK, 2),
            ("task", NOT_A_TASK, 1),
            ("overlay", GONE_OVERLAY, 3),
        }
        known = {(kind, name["name"]) for kind, entry in listed.items() for name in entry["names"] if name["known"]}
        assert {
            ("loop", self.known_loop),
            ("setting", f"{FACTORY_OVERLAY}:notion_token_pass_key"),
            ("setting", "default_mode"),
            ("task", run_self_improve.module_path),
            ("overlay", FACTORY_OVERLAY),
        } <= known

    def test_the_snapshot_only_reads(self) -> None:
        with ExitStack() as stack:
            captured = [stack.enter_context(CaptureQueriesContext(connections[alias])) for alias in connections]
            _names()

        statements = [query["sql"].lstrip().split(maxsplit=1)[0].upper() for context in captured for query in context]
        assert statements, "no query was captured, so nothing was proven"
        assert set(statements) == {"SELECT"}

    def test_the_plain_listing_says_known_unknown_or_unreadable_per_line(self) -> None:
        out = StringIO()
        with patch.object(DBTaskResult.objects, "exclude", side_effect=OperationalError("no such table")):
            call_command("box", "names", stdout=out)

        lines = out.getvalue().splitlines()
        assert f"loop\tunknown\t{GONE_LOOP}\t2" in lines
        assert f"loop\tknown\t{self.known_loop}\t1" in lines
        assert "task\tunreadable\tOperationalError: no such table" in lines
