"""The prepared work brief names the skills whose application the receipt checks."""

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from teatree.agents._runner_env import DispatchCredential
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.harness_dispatch import DispatchHarness
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.agents.prompt import build_task_prompt
from teatree.agents.runner import run_agent
from teatree.agents.runner_preparation import Preflight, prepare_run
from teatree.core.modelkit.phases import ARCHITECTURAL_REVIEW_PHASE
from teatree.core.models import BotPing, Session, Task
from teatree.core.review.architectural_review_measurement import measure_review_checkout
from teatree.paths import SourceTree
from tests._git_repo import make_git_repo, run_git
from tests.factories import planned_ticket
from tests.teatree_agents._sdk_fake import FakeHarnessSession, fake_sdk, success_stream
from tests.teatree_core.factory._active_phase_fixture import allow_legacy_active_duplicates


def _architecture_preflight() -> Preflight:
    return Preflight(
        stage_skills=[],
        dispatch=DispatchHarness(
            harness=SimpleNamespace(capabilities=HarnessCapabilities()),
            name="claude_sdk",
            provider=None,
            model=None,
        ),
        skills=[],
    )


class TestPreparedSkillBrief(TestCase):
    def _record_reviewed(self, task: Task, phase: str) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            record_result_envelope(task, {"summary": "Reviewed source"}, phase=phase)

    def test_claude_sweep_still_embeds_all_declared_skills(self) -> None:
        ticket = planned_ticket(repos=["souliane/teatree"], overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="backlog_sweep")
        dispatch = DispatchHarness(
            harness=SimpleNamespace(capabilities=HarnessCapabilities()),
            name="claude_sdk",
            provider=None,
            model=None,
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("custom-sweep", "companion"):
                skill = root / name
                skill.mkdir()
                (skill / "SKILL.md").write_text(f"# {name}\nFollow this skill.\n")
            with (
                patch("teatree.agents.skill_injection.harness_skills_dirs", return_value=[root]),
                patch("teatree.agents.skill_assurance.harness_skills_dirs", return_value=[root]),
                patch("teatree.agents.runner_preparation._native_compaction_env", return_value=None),
            ):
                prepared = prepare_run(
                    task,
                    Preflight(stage_skills=[], dispatch=dispatch, skills=["custom-sweep", "companion"]),
                    phase="backlog_sweep",
                    handoff=None,
                    credential=DispatchCredential(),
                )

        assert prepared.skill_assurance["injected"] == ["custom-sweep", "companion"]

    def test_the_brief_names_every_requested_skill(self) -> None:
        ticket = planned_ticket(repos=["souliane/teatree"], overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

        with fake_sdk(success_stream({"summary": "done"})):
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        requested = attempt.result["skill_assurance"]["requested"]
        brief = FakeHarnessSession.prompts[0]
        lines = [line for line in brief.splitlines() if "skill_application" in line]
        assert requested
        assert len(lines) == 1
        assert all(name in lines[0] for name in requested)

    def test_the_brief_is_unchanged_when_no_skill_is_requested(self) -> None:
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="retro")
        dispatch = DispatchHarness(
            harness=SimpleNamespace(capabilities=HarnessCapabilities()),
            name="claude_sdk",
            provider=None,
            model=None,
        )

        prepared = prepare_run(
            task,
            Preflight(stage_skills=[], dispatch=dispatch, skills=[]),
            phase="retro",
            handoff=None,
            credential=DispatchCredential(),
        )

        assert prepared.skill_assurance["requested"] == []
        assert prepared.prompt == build_task_prompt(task, skills=[], stage_skills=[])

    def test_architectural_review_measures_before_dispatch_and_reports_the_trend(self) -> None:
        ticket = planned_ticket()
        phase = ARCHITECTURAL_REVIEW_PHASE
        with tempfile.TemporaryDirectory() as directory:
            root = make_git_repo(Path(directory))
            source = root / "src" / "teatree" / "core" / "example.py"
            source.parent.mkdir(parents=True)
            loop_source = source.parent.parent / "loop" / "example.py"
            loop_source.parent.mkdir()
            loop_source.write_text("def load():\n" + "    import teatree.loop.other\n" * 3, encoding="utf-8")
            ledger = root / "tests" / "quality" / "deferred_import_pegs.toml"
            ledger.parent.mkdir(parents=True)
            ledger.write_text(
                f'[intra_core]\n"{source.relative_to(root)}" = 1\n'
                f'[intra_loop]\n"{loop_source.relative_to(root)}" = 1\n',
                encoding="utf-8",
            )
            allow_legacy_active_duplicates()
            tasks = [
                Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
                for _ in range(2)
            ]

            previous_head = ""
            for step, task in enumerate(reversed(tasks), start=1):
                source.write_text("def load():\n" + "    import teatree.core.other\n" * step, encoding="utf-8")
                run_git(root, "add", "src", "tests")
                run_git(root, "commit", "-qm", "source")
                head = run_git(root, "rev-parse", "HEAD")
                task.claim(claimed_by="loop-slot")
                with patch.dict(os.environ, {SourceTree.SETTING: directory}):
                    if step == 1:
                        untracked = source.with_name("untracked.py")
                        untracked.write_text("extra = True\n", encoding="utf-8")
                        with self.subTest("untracked source"):
                            dirty = prepare_run(
                                task,
                                _architecture_preflight(),
                                phase=phase,
                                handoff=None,
                                credential=DispatchCredential(),
                            )
                            assert "Architecture measurements unavailable for this checkout." in dirty.prompt
                        untracked.unlink()
                    prepared = prepare_run(
                        task, _architecture_preflight(), phase=phase, handoff=None, credential=DispatchCredential()
                    )

                assert f"Architecture measurements at {head[:12]}" in prepared.prompt
                assert (
                    f"src/teatree/core: LOC={step + 1} modules=1 functions=1 suppressions=0"
                    in prepared.prompt.splitlines()
                )
                expected_pegs = {
                    f"deferred_imports={step + 3}",
                    "deferred_import_pegs=2",
                    f"deferred_import_over_peg_files={step}",
                }
                assert expected_pegs <= set(
                    prepared.prompt.partition(f"at {head[:12]}: ")[2].partition(".")[0].split(", ")
                )
                self._record_reviewed(task, phase)
                receipt = BotPing.objects.get(idempotency_key=f"architectural-review:completed:{task.pk}")
                assert f"Architecture measurements at {head[:12]}" in receipt.text
                assert expected_pegs <= set(
                    receipt.text.partition(f"at {head[:12]}: ")[2].partition(".")[0].split(", ")
                )
                if previous_head:
                    changes = receipt.text.partition(f"Change since {previous_head[:12]}: ")[2]
                    assert set(changes.partition(".")[0].split(", ")) == {
                        "loc +1",
                        "modules +0",
                        "functions +0",
                        "suppressions +0",
                        "over_cap +0",
                        "deferred_imports +1",
                        "deferred_import_pegs +0",
                        "deferred_import_over_peg_files +1",
                        "direct_db_uses +0",
                    }
                else:
                    assert receipt.text.endswith("First measurement. Import graph unavailable.")
                previous_head = head

    def test_architectural_review_reports_internal_cycles_and_direct_database_use(self) -> None:
        ticket = planned_ticket()
        phase = ARCHITECTURAL_REVIEW_PHASE
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
        task.claim(claimed_by="loop-slot")
        with tempfile.TemporaryDirectory() as directory:
            root = make_git_repo(Path(directory))
            source = root / "src" / "teatree" / "core"
            source.mkdir(parents=True)
            (source / "left.py").write_text(
                "from typing import TYPE_CHECKING\n"
                "from django.db import connection as db\n"
                "from teatree.core.models import Ticket\n"
                "if TYPE_CHECKING:\n"
                "    from . import right\n"
                "def read():\n"
                "    with db.cursor() as cursor:\n"
                "        return Ticket.objects.filter(pk=cursor.rowcount)\n",
                encoding="utf-8",
            )
            (source / "right.py").write_text("import teatree.core.left\n", encoding="utf-8")
            (source / "upstream.py").write_text("from . import right\n", encoding="utf-8")
            (root / "tach.toml").write_text(
                'source_roots = ["src"]\nignore_type_checking_imports = false\n'
                '[[modules]]\npath = "teatree.core"\ndepends_on = []\n',
                encoding="utf-8",
            )
            run_git(root, "add", "src", "tach.toml")
            run_git(root, "commit", "-qm", "source")
            head = run_git(root, "rev-parse", "HEAD")
            with patch.dict(os.environ, {SourceTree.SETTING: directory}):
                prepared = prepare_run(
                    task, _architecture_preflight(), phase=phase, handoff=None, credential=DispatchCredential()
                )

        self._record_reviewed(task, phase)
        receipt = BotPing.objects.get(idempotency_key=f"architectural-review:completed:{task.pk}")
        for surface, report in (("brief", prepared.prompt), ("receipt", receipt.text)):
            values = report.partition(f"at {head[:12]}: ")[2].partition(".")[0].split(", ")
            with self.subTest(surface=surface, measure="cycles"):
                assert "internal_import_cycle_groups=1" in values
            with self.subTest(surface=surface, measure="database use"):
                assert "direct_db_uses=2" in values

    def test_architectural_review_reports_boundary_outcomes_for_each_measured_head(self) -> None:
        ticket = planned_ticket()
        phase = ARCHITECTURAL_REVIEW_PHASE
        with tempfile.TemporaryDirectory() as directory:
            root = make_git_repo(Path(directory))
            package = root / "src" / "teatree"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text('raise RuntimeError("source must stay static")\n', encoding="utf-8")
            (package / "left.py").write_text("from teatree import right\n", encoding="utf-8")
            (package / "right.py").write_text("value = 1\n", encoding="utf-8")
            (package / "unused.py").write_text("value = 2\n", encoding="utf-8")
            tach = root / "tach.toml"
            config = root / "pyproject.toml"
            for tach_edge, forbidden, plugin, expected in (
                ('"teatree.right"', "teatree.right", "", "Tach passed, Import Linter failed"),
                ("", "teatree.unused", "", "Tach failed, Import Linter passed"),
                (
                    '"teatree.right"',
                    "teatree.right",
                    'contract_types = ["custom: teatree.Custom"]\n',
                    "Tach passed, Import Linter unavailable",
                ),
            ):
                tach.write_text(
                    'source_roots = ["src"]\n[[modules]]\npath = "teatree.left"\n'
                    f'depends_on = [{tach_edge}]\n[[modules]]\npath = "teatree.right"\ndepends_on = []\n',
                    encoding="utf-8",
                )
                config.write_text(
                    '[tool.importlinter]\nroot_packages = ["teatree"]\n'
                    f'{plugin}[[tool.importlinter.contracts]]\nname = "Module boundary"\ntype = "forbidden"\n'
                    f'source_modules = ["teatree.left"]\nforbidden_modules = ["{forbidden}"]\n',
                    encoding="utf-8",
                )
                run_git(root, "add", "src", "tach.toml", "pyproject.toml")
                run_git(root, "commit", "-qm", "boundary")
                head = run_git(root, "rev-parse", "HEAD")
                task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
                task.claim(claimed_by="loop-slot")
                with patch.dict(os.environ, {SourceTree.SETTING: directory}):
                    prepared = prepare_run(
                        task, _architecture_preflight(), phase=phase, handoff=None, credential=DispatchCredential()
                    )
                self._record_reviewed(task, phase)
                receipt = BotPing.objects.get(idempotency_key=f"architectural-review:completed:{task.pk}")
                for surface, report in (("brief", prepared.prompt), ("receipt", receipt.text)):
                    with self.subTest(surface=surface, expected=expected):
                        assert f"Architecture measurements at {head[:12]}" in report
                        assert all(outcome in report for outcome in expected.split(", "))

    def test_architectural_review_keeps_structure_when_the_peg_ledger_is_invalid(self) -> None:
        ticket = planned_ticket()
        phase = ARCHITECTURAL_REVIEW_PHASE
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
        task.claim(claimed_by="loop-slot")
        with tempfile.TemporaryDirectory() as directory:
            root = make_git_repo(Path(directory))
            source = root / "src" / "teatree" / "core" / "example.py"
            source.parent.mkdir(parents=True)
            source.write_text("def load():\n    return 1\n", encoding="utf-8")
            ledger = root / "tests" / "quality" / "deferred_import_pegs.toml"
            ledger.parent.mkdir(parents=True)
            ledger.write_text(f'[intra_core]\n"{source.relative_to(root)}" = -1\n[intra_loop]\n', encoding="utf-8")
            run_git(root, "add", "src", "tests")
            run_git(root, "commit", "-qm", "source")
            head = run_git(root, "rev-parse", "HEAD")
            with patch.dict(os.environ, {SourceTree.SETTING: directory}):
                prepared = prepare_run(
                    task, _architecture_preflight(), phase=phase, handoff=None, credential=DispatchCredential()
                )

        assert f"Architecture measurements at {head[:12]}" in prepared.prompt
        assert "src/teatree/core: LOC=2 modules=1 functions=1 suppressions=0" in prepared.prompt.splitlines()
        assert "Deferred-import measurements unavailable." in prepared.prompt
        self._record_reviewed(task, phase)
        receipt = BotPing.objects.get(idempotency_key=f"architectural-review:completed:{task.pk}")
        assert f"Architecture measurements at {head[:12]}" in receipt.text
        assert "Deferred-import measurements unavailable." in receipt.text

    def test_architecture_does_not_measure_a_directory_inside_another_checkout(self) -> None:
        ticket = planned_ticket()
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase=ARCHITECTURAL_REVIEW_PHASE,
        )
        with tempfile.TemporaryDirectory() as directory:
            root = make_git_repo(Path(directory))
            nested = root / "nested"
            for project in (root, nested):
                source = project / "src" / "example.py"
                source.parent.mkdir(parents=True)
                source.write_text("value = 1\n", encoding="utf-8")
            run_git(root, "add", "src", "nested")
            run_git(root, "commit", "-qm", "source")
            assert "Architecture measurements at" in measure_review_checkout(task, root)
            assert measure_review_checkout(task, nested) == "Architecture measurements unavailable for this checkout."

    def test_architecture_receipt_omits_legacy_measurements_from_trend(self) -> None:
        ticket = planned_ticket()
        phase = ARCHITECTURAL_REVIEW_PHASE
        allow_legacy_active_duplicates()
        legacy, current = [
            Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
            for _ in range(2)
        ]
        ticket.merge_extra(
            merge_into_dicts={
                "architecture_review_measurements": {
                    str(legacy.pk): {"head": "a" * 40, "counts": {"loc": 1}},
                    str(current.pk): {
                        "head": "b" * 40,
                        "counts": {"loc": 2},
                        "captured_at": "2026-01-01T10:00:00.000000+00:00",
                    },
                },
            },
        )
        current.claim(claimed_by="loop-slot")
        self._record_reviewed(current, phase)
        receipt = BotPing.objects.get(idempotency_key=f"architectural-review:completed:{current.pk}")
        assert "Architecture measurements at bbbbbbbbbbbb: loc=2. First measurement." in receipt.text
