"""The overlay CLI's hardcoded DJANGO_GROUPS must expose every ticket subcommand.

`t3 <overlay> ticket <sub>` dispatch is driven by the explicit
``DJANGO_GROUPS`` table in ``teatree.cli.overlay``. A subcommand absent from
that table is unreachable via the overlay CLI even though the core
``ticket`` management command defines it — exactly the regression this guards.
"""

from collections import Counter
from pathlib import Path
from unittest.mock import patch

import typer
from typer.testing import CliRunner

from teatree.cli.loop.preset import register as register_preset
from teatree.cli.overlay import DJANGO_GROUPS, OverlayAppBuilder
from teatree.core.management.commands.e2e import Command as E2eCommand
from teatree.core.management.commands.honesty import Command as HonestyCommand
from teatree.core.management.commands.learnings import Command as LearningsCommand
from teatree.core.management.commands.lifecycle import Command as LifecycleCommand
from teatree.core.management.commands.loop_preset import Command as LoopPresetCommand
from teatree.core.management.commands.notify import Command as NotifyCommand
from teatree.core.management.commands.pr import Command as PrCommand
from teatree.core.management.commands.questions import Command as QuestionsCommand
from teatree.core.management.commands.run import Command as RunCommand
from teatree.core.management.commands.worktree import Command as WorktreeCommand


def _ticket_subcommands() -> set[str]:
    return {name for name, _desc in DJANGO_GROUPS["ticket"].subcommands}


def test_worktree_attest_is_reachable() -> None:
    assert "attest" in {name for name, _desc in DJANGO_GROUPS["worktree"].subcommands}
    assert hasattr(WorktreeCommand, "attest")


def _honesty_subcommands() -> set[str]:
    return {name for name, _desc in DJANGO_GROUPS["honesty"].subcommands}


def _lifecycle_subcommands() -> set[str]:
    return {name for name, _desc in DJANGO_GROUPS["lifecycle"].subcommands}


def _e2e_subcommands() -> set[str]:
    return {name for name, _desc in DJANGO_GROUPS["e2e"].subcommands}


def _run_subcommands() -> set[str]:
    return {name for name, _desc in DJANGO_GROUPS["run"].subcommands}


def _pr_subcommands() -> set[str]:
    return {name for name, _desc in DJANGO_GROUPS["pr"].subcommands}


def _learnings_subcommands() -> set[str]:
    return {name for name, _desc in DJANGO_GROUPS["learnings"].subcommands}


def _notify_subcommands() -> set[str]:
    return {name for name, _desc in DJANGO_GROUPS["notify"].subcommands}


def _questions_subcommands() -> set[str]:
    return {name for name, _desc in DJANGO_GROUPS["questions"].subcommands}


def test_ticket_partial_merge_report_routes_through_the_overlay_cli(tmp_path: Path) -> None:
    app = OverlayAppBuilder(overlay_name="example", project_path=tmp_path).build()
    with patch("teatree.cli.overlay.run_streamed") as run:
        result = CliRunner().invoke(app, ["ticket", "partial-merge-report", "--json"])
    assert result.exit_code == 0, result.output
    assert run.call_args.args[0][-3:] == ["ticket", "partial-merge-report", "--json"]


def test_ticket_unsettle_routes_through_the_overlay_cli(tmp_path: Path) -> None:
    app = OverlayAppBuilder(overlay_name="example", project_path=tmp_path).build()
    with patch("teatree.cli.overlay.run_streamed") as run:
        result = CliRunner().invoke(app, ["ticket", "unsettle", "42", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert run.call_args.args[0][-4:] == ["ticket", "unsettle", "42", "--dry-run"]


def test_ticket_group_exposes_comment() -> None:
    assert "comment" in _ticket_subcommands()


def test_ticket_group_exposes_known_subcommands() -> None:
    assert {"transition", "list", "sync-completions", "comment"} <= _ticket_subcommands()


def test_lifecycle_group_exposes_record_review_context() -> None:
    assert "record-review-context" in _lifecycle_subcommands()


def test_lifecycle_subcommands_map_to_real_command_methods() -> None:
    for name in _lifecycle_subcommands():
        assert hasattr(LifecycleCommand, name.replace("-", "_")), name


def test_e2e_group_exposes_write_plan_from_seams() -> None:
    # ``write-plan-from-seams`` is defined on the e2e management command; without
    # a bridge entry in DJANGO_GROUPS it would be unreachable from the installed
    # CLI even though the command exists — the class of regression this guards.
    assert "write-plan-from-seams" in _e2e_subcommands()


def test_e2e_group_exposes_tracked_manifest() -> None:
    # ``tracked-manifest`` prints the authored half of a manifest so a
    # private test repo can commit a byte-stable file; without a DJANGO_GROUPS
    # bridge entry it would be unreachable from the installed CLI.
    assert "tracked-manifest" in _e2e_subcommands()


def test_e2e_subcommands_map_to_real_command_methods() -> None:
    for name in _e2e_subcommands():
        assert hasattr(E2eCommand, name.replace("-", "_")), name


def test_run_group_exposes_canonical_targeted_e2e_alias() -> None:
    assert "e2e" in _run_subcommands()
    assert hasattr(RunCommand, "e2e")


def test_run_e2e_alias_forwards_the_target_to_the_e2e_runner() -> None:
    with patch("teatree.core.management.commands.e2e.Command.run", return_value="E2E completed") as run:
        result = RunCommand().e2e("e2e/order-summary.spec.ts")

    assert result == "E2E completed"
    run.assert_called_once_with(
        work_item="",
        test_path="e2e/order-summary.spec.ts",
        at="",
        target="",
        update_snapshots=False,
        docker=True,
        linked_to=0,
        branch="",
    )
    forwarded_arguments = (*run.call_args.args, *run.call_args.kwargs.values())
    assert not any(isinstance(argument, typer.models.OptionInfo) for argument in forwarded_arguments)


def test_honesty_group_exposes_escalate() -> None:
    # ``skills/rules/SKILL.md`` § "Escalate Honesty-Critical Verification"
    # tells the agent to run ``t3 <overlay> honesty escalate``. The Django
    # management command exists, but without a DJANGO_GROUPS bridge entry the
    # overlay CLI returned "No such command 'honesty'" — the rule referenced a
    # CLI that did not resolve. This pins the bridge so the rule stays runnable.
    assert "escalate" in _honesty_subcommands()


def test_honesty_group_dispatches_to_core() -> None:
    # The honesty command lives in ``teatree.core.management.commands``; it must
    # route via ``managepy_core`` (python -m teatree), not the overlay manage.py.
    assert DJANGO_GROUPS["honesty"].dispatches_to_core("escalate") is True


def test_honesty_subcommands_map_to_real_command_methods() -> None:
    for name in _honesty_subcommands():
        assert hasattr(HonestyCommand, name.replace("-", "_")), name


def test_pr_group_exposes_the_merge_void_on_the_core_command() -> None:
    assert "void-merge" in _pr_subcommands()
    assert DJANGO_GROUPS["pr"].dispatches_to_core("void-merge") is True
    assert hasattr(PrCommand, "void_merge")


def test_architectural_review_publication_routes_through_the_overlay_cli(tmp_path: Path) -> None:
    app = OverlayAppBuilder(overlay_name="example", project_path=tmp_path).build()
    with patch("teatree.cli.overlay.run_streamed") as run:
        result = CliRunner().invoke(app, ["pr", "publish-review", "--branch-name"])
    assert result.exit_code == 0, result.output
    assert run.call_args.args[0][-3:] == ["pr", "publish-review", "--branch-name"]


def test_loop_preset_group_exposes_every_management_subcommand() -> None:
    # Caught a management subcommand that shipped with no CLI bridge entry, so
    # `t3 <overlay> availability autonomous-away` answered "No such command" while the
    # feature and its docs said otherwise. An earlier change retired that group and folded the mode
    # surface into `t3 loop preset`, so the same guard now watches the bridge that
    # replaced it: every verb the management command defines must be reachable.
    preset_app = typer.Typer()
    register_preset(preset_app)
    bridged = {
        command.name for group in preset_app.registered_groups for command in group.typer_instance.registered_commands
    }
    defined = {command.name for command in LoopPresetCommand.typer_app.registered_commands}
    assert {"use", "auto", "show"} <= defined, f"the mode verbs vanished from the command: {sorted(defined)}"
    assert defined <= bridged, f"unbridged loop_preset subcommand(s): {sorted(defined - bridged)}"


def test_learnings_group_exposes_show_add_edit() -> None:
    assert {"show", "add", "edit"} <= _learnings_subcommands()


def test_learnings_group_dispatches_to_core() -> None:
    # ``learnings`` lives in ``teatree.core.management.commands``; it must
    # route via ``managepy_core`` (python -m teatree), not the overlay manage.py.
    assert DJANGO_GROUPS["learnings"].dispatches_to_core("show") is True


def test_learnings_subcommands_map_to_real_command_methods() -> None:
    for name in _learnings_subcommands():
        assert hasattr(LearningsCommand, name.replace("-", "_")), name


def test_notify_group_exposes_requested_dm_surface() -> None:
    assert "dm" in _notify_subcommands()


def test_notify_subcommands_map_to_real_command_methods() -> None:
    for name in _notify_subcommands():
        assert hasattr(NotifyCommand, name.replace("-", "_")), name


def test_questions_group_exposes_every_management_subcommand() -> None:
    # An earlier change replaced the in-hook Slack-mirror transport with a `questions mirror`
    # delivery kick on the management command, but DJANGO_GROUPS["questions"] was
    # never updated — `t3 <overlay> questions mirror` answered "No such command"
    # while `call_command("questions", "mirror", ...)` worked fine. Same regression
    # shape as `test_loop_preset_group_exposes_every_management_subcommand` above,
    # generalised via the resolved Click tree so an implicit (unnamed) `@command()`
    # is still caught correctly.
    click_cmd = typer.main.get_command(QuestionsCommand.typer_app)
    defined = set(click_cmd.commands.keys())
    bridged = _questions_subcommands()
    assert defined <= bridged, f"unbridged questions subcommand(s): {sorted(defined - bridged)}"


def test_no_group_registers_the_same_command_twice() -> None:
    # Click keeps the LAST registration of a repeated name and silently discards the
    # rest, so a duplicate ships one arbitrary help text and no error. Every existing
    # DJANGO_GROUPS guard reads `subcommands` through a set comprehension, which
    # absorbs the repeat — this is the one that can see it.
    repeated = {
        group: sorted(name for name, count in Counter(name for name, _desc in spec.subcommands).items() if count > 1)
        for group, spec in DJANGO_GROUPS.items()
    }
    assert {group: names for group, names in repeated.items() if names} == {}
