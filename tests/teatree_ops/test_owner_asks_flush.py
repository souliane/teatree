"""``asks flush``: a session may stop only when everything it still runs is recorded in the ledger."""

import ast
import json
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management.base import CommandError
from django.test import TestCase

from teatree.core.models import Session, Task, Ticket
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_values import Evidence
from teatree.ops.models.owner_ask_vocabulary import Actor, AskState, RefKind
from tests._factory_owned import SRC_ROOT, instance_sources
from tests._owner_ask_kit import (
    advance_to,
    ask_in,
    asks,
    confirmed,
    core_agrees_on_the_owner,
    filed_ask,
    register_owner,
)

SOURCE = SRC_ROOT


def a_local_task() -> Task:
    ticket = Ticket.objects.create(issue_url="https://gitlab.com/o/p/-/issues/3")
    return Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="local"), phase="coding"
    )


class TestAnUnrecordedLocalItemStopsTheSession(TestCase):
    def setUp(self) -> None:
        register_owner()
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def manifest(self, *items: tuple[str, str]) -> str:
        path = self.folder / "manifest.json"
        path.write_text(json.dumps({"items": [{"kind": kind, "ref": ref} for kind, ref in items]}), encoding="utf-8")
        return str(path)

    def test_flush_refuses_while_a_local_task_is_not_in_the_ledger(self) -> None:
        ask, task = ask_in(AskState.IN_FLIGHT), a_local_task()
        manifest = self.manifest(("task", str(task.pk)))

        code, out = asks("flush", "--file", manifest)

        assert code == 1
        assert f"UNRECORDED task {task.pk}" in out
        assert f"asks evidence <ask> --kind task --ref {task.pk}" in out
        assert "NOT FLUSHED: 1 item(s)" in out

        assert asks("evidence", str(ask.pk), "--kind", "task", "--ref", str(task.pk))[0] == 0
        code, out = asks("flush", "--file", manifest)

        assert (code, "flushed: 1 item(s)" in out) == (0, True)

    def test_a_task_under_an_open_asks_own_task_is_in_the_ledger_without_being_recorded_again(self) -> None:
        ask, root = ask_in(AskState.IN_FLIGHT), a_local_task()
        child = Task.objects.create(ticket=root.ticket, session=root.session, phase="coding", parent_task=root)
        OwnerAsk.objects.filter(pk=ask.pk).update(task=root)

        assert asks("flush", "--file", self.manifest(("task", str(child.pk))))[0] == 0

    def test_each_kind_of_local_work_is_refused_until_the_ledger_records_it(self) -> None:
        ask = confirmed(ask_in(AskState.IN_FLIGHT))
        script = self.folder / "watch.sh"
        script.write_text("echo watching\n", encoding="utf-8")
        recording = {
            "script": (str(script), ["evidence", str(ask.pk), "--kind", "file", "--ref", str(script)]),
            "timer": (
                "cron:nightly",
                ["evidence", str(ask.pk), "--kind", "note", "--ref", "cron:nightly", "--observed", "stop: crontab -r"],
            ),
            "watcher": (
                "watch:ci",
                ["evidence", str(ask.pk), "--kind", "note", "--ref", "watch:ci", "--observed", "exited: lease lost"],
            ),
            "peer": ("agent-77", ["link", str(ask.pk), "--agent-id", "agent-77"]),
        }

        for kind, (ref, record) in recording.items():
            manifest = self.manifest((kind, ref))
            with self.subTest(kind=kind):
                assert asks("flush", "--file", manifest)[0] == 1
                assert asks(*record)[0] == 0
                assert asks("flush", "--file", manifest)[0] == 0

    def test_a_script_that_changed_or_vanished_since_it_was_recorded_is_not_in_the_ledger_any_more(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)
        script = self.folder / "watch.sh"
        script.write_text("echo watching\n", encoding="utf-8")
        asks("evidence", str(ask.pk), "--kind", "file", "--ref", str(script))
        manifest = self.manifest(("script", str(script)))
        assert asks("flush", "--file", manifest)[0] == 0

        script.write_text("echo something else\n", encoding="utf-8")
        code, out = asks("flush", "--file", manifest)
        assert (code, "reads back changed" in out) == (1, True)

        script.unlink()
        code, out = asks("flush", "--file", manifest)
        assert (code, "cannot read" in out) == (1, True)

    def test_an_item_only_a_closed_ask_holds_is_not_in_the_ledger(self) -> None:
        ask, task = filed_ask(), a_local_task()
        ask.record_evidence(Evidence(RefKind.TASK, str(task.pk)), actor=Actor.AGENT)
        with core_agrees_on_the_owner():
            advance_to(ask, AskState.ACKNOWLEDGED)

        assert asks("flush", "--file", self.manifest(("task", str(task.pk))))[0] == 1

    def test_no_manifest_an_empty_one_or_an_unknown_kind_is_refused_and_an_empty_list_says_nothing_runs(self) -> None:
        empty = self.folder / "empty.json"
        empty.write_text("", encoding="utf-8")

        for file, reason in (
            (str(self.folder / "missing.json"), "cannot read the manifest"),
            (str(empty), "no manifest"),
            (self.manifest(("daemon", "x")), "unknown kind"),
        ):
            with self.subTest(reason=reason), pytest.raises(CommandError, match=reason):
                asks("flush", "--file", file)
        with patch("sys.stdin", StringIO("")), pytest.raises(CommandError, match="no manifest"):
            asks("flush")

        code, out = asks("flush", "--file", self.manifest())
        assert (code, "nothing runs locally" in out) == (0, True)

    def test_done_check_runs_the_same_check_and_without_a_manifest_says_it_did_not(self) -> None:
        with core_agrees_on_the_owner():
            ask_in(AskState.ACKNOWLEDGED)
        task = a_local_task()

        code, out = asks("status", "--done-check", "--local-work", self.manifest(("task", str(task.pk))))
        assert (code, f"UNRECORDED task {task.pk}" in out) == (1, True)

        code, out = asks("status", "--done-check")
        assert (code, "LOCAL WORK NOT CHECKED" in out) == (0, True)


def test_the_done_check_and_the_flush_verb_take_every_verdict_from_the_one_module() -> None:
    tree = ast.parse((SOURCE / "ops" / "management" / "commands" / "asks.py").read_text(encoding="utf-8"))
    taken = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "ledger_flush"
    }
    defined = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}

    assert taken == {"done_check", "flush", "FlushVerdict"}
    assert not {name for name in defined if "waits_on" in name or "still_open" in name}
    assert sorted(path.name for path in instance_sources() if "NOT DONE" in path.read_text(encoding="utf-8")) == [
        "flush.py"
    ]
