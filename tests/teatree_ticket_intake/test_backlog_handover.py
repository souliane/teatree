import re
from collections.abc import Callable, Mapping
from functools import partial
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.core.models import ImplementedIssueMarker, Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.backlog_handover import BacklogHandover
from tests._factory_label_forge_kit import BILLINGAPI, FACTORY, TOKENS, FakeGitLab

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("factory_scene")]

VM_BOX = "factory::vm-box"
KUBE_BOX = "factory::kube-box"
TRACKER = "example-group/tracker"
CLIENT = "example-group/example-client"
OUTSIDE = "not handed over, outside the factory's own repos"
_COMMAND = "teatree.ops.management.commands.hand_over_backlog"


def _url(kind: str, iid: int) -> str:
    return f"https://gitlab.com/{BILLINGAPI}/-/{kind}/{iid}"


def _elsewhere(project: str, iid: int) -> str:
    return f"https://gitlab.com/{project}/-/issues/{iid}"


@pytest.fixture
def forge() -> FakeGitLab:
    forge = FakeGitLab()
    forge.add("issues", 1, labels=(VM_BOX,))
    forge.add("issues", 2, author="a-colleague", labels=(VM_BOX, "factory::parked"))
    forge.add("issues", 3, labels=(VM_BOX,))
    forge.add("issues", 4, labels=(KUBE_BOX,))
    forge.add("issues", 5)
    forge.add("issues", 6, labels=(VM_BOX, KUBE_BOX))
    forge.add("merge_requests", 7, labels=(VM_BOX,))
    forge.add("issues", 8, labels=(VM_BOX,))
    forge.add("issues", 9, labels=(VM_BOX,))
    forge.add("issues", 10, labels=(VM_BOX,))
    forge.add("issues", 11, labels=(VM_BOX,))
    forge.add("issues", 12, labels=(VM_BOX,))
    forge.close(forge.add("issues", 13, labels=(VM_BOX,)))
    forge.add("issues", 14, labels=("factory::", "factory::Bad Name", "Factory::POC control", "backend"))
    forge.add("issues", 21, project=TRACKER, labels=(VM_BOX,))
    forge.add("issues", 22, project=TRACKER, labels=(VM_BOX,))
    forge.add("issues", 23, project=CLIENT, labels=(VM_BOX,))
    forge.add("issues", 24, project=TRACKER, labels=(KUBE_BOX,))
    forge.label(FACTORY, VM_BOX, KUBE_BOX)
    Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url=_url("work_items", 3), state=Ticket.State.PLAN_RECORDED)
    Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url=_url("issues", 8), state=Ticket.State.CODED)
    Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url=_url("issues", 9))
    Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url=_url("issues", 10))
    ImplementedIssueMarker.objects.claim(_url("issues", 10), FACTORY_OVERLAY)
    Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url=_url("issues", 11), state=Ticket.State.DELIVERED)
    Ticket.objects.create(overlay="another-overlay", issue_url=_url("issues", 12))
    Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url=_url("issues", 13))
    return forge


def _run(
    forge: FakeGitLab,
    *args: str,
    terminal: bool = True,
    tokens: Mapping[str, str] = TOKENS,
    out: StringIO | None = None,
) -> str:
    out = out or StringIO()
    with (
        patch(f"{_COMMAND}.direct_owner_action", return_value=terminal),
        patch(f"{_COMMAND}.BacklogHandover", partial(BacklogHandover, client=forge.client())),
        patch("teatree.seam_default.config.DefaultOverlayConfig._read_secret", side_effect=tokens.__getitem__),
    ):
        call_command("hand_over_backlog", *args, stdout=out)
    return out.getvalue()


def _begin_planning(issue_url: str) -> None:
    Ticket.objects.get(issue_url=issue_url).begin_planning()


def _claim(issue_url: str) -> None:
    ImplementedIssueMarker.objects.claim(issue_url, FACTORY_OVERLAY)


class TestBacklogHandover:
    def test_the_dry_run_lists_the_issues_this_box_is_not_working_and_writes_nothing(self, forge: FakeGitLab) -> None:
        unstarted = Ticket.objects.get(issue_url=_url("issues", 9))

        out = _run(forge, "--to", "kube-box", terminal=False)

        assert forge.puts == []
        unstarted.refresh_from_db()
        assert unstarted.state == Ticket.State.NOT_STARTED
        assert out.splitlines() == [
            f"would move to {KUBE_BOX}\t{_url('issues', 1)}",
            f"would move to {KUBE_BOX}\t{_url('issues', 2)}",
            f"would move to {KUBE_BOX}\t{_url('issues', 9)}",
            f"would move to {KUBE_BOX}\t{_url('issues', 11)}",
            f"would move to {KUBE_BOX}\t{_url('issues', 12)}",
            f"would set aside ticket {unstarted.pk}\t{_url('issues', 9)}",
            f"stays, this box is working it\t{_url('issues', 3)}",
            f"stays, this box is working it\t{_url('issues', 8)}",
            f"stays, this box is working it\t{_url('issues', 10)}",
            f"{OUTSIDE}\t{_elsewhere(CLIENT, 23)}",
            f"{OUTSIDE}\t{_elsewhere(TRACKER, 21)}",
            f"{OUTSIDE}\t{_elsewhere(TRACKER, 22)}",
            "5 item(s) would move",
        ]

    def test_apply_hands_over_what_this_box_has_not_started_and_sets_its_unstarted_ticket_aside(
        self, forge: FakeGitLab
    ) -> None:
        _run(forge, "--to", "kube-box", "--apply")

        assert forge.puts == [_url("issues", n) for n in (1, 2, 9, 11, 12)]
        assert forge.items[BILLINGAPI, "issues", 1]["labels"] == [KUBE_BOX]
        assert forge.items[BILLINGAPI, "issues", 2]["labels"] == ["factory::parked", KUBE_BOX]
        unstarted = Ticket.objects.get(issue_url=_url("issues", 9))
        assert (unstarted.state, unstarted.extra["ignored_from"]) == (Ticket.State.IGNORED, Ticket.State.NOT_STARTED)
        assert Ticket.objects.get(issue_url=_url("work_items", 3)).state == Ticket.State.PLAN_RECORDED
        assert Ticket.objects.get(issue_url=_url("issues", 8)).state == Ticket.State.CODED
        assert Ticket.objects.get(issue_url=_url("issues", 10)).state == Ticket.State.NOT_STARTED
        assert Ticket.objects.get(issue_url=_url("issues", 11)).state == Ticket.State.DELIVERED
        assert Ticket.objects.get(issue_url=_url("issues", 12)).state == Ticket.State.NOT_STARTED
        assert "0 item(s) would move" in _run(forge, "--to", "kube-box")

    @pytest.mark.parametrize("start", [_begin_planning, _claim])
    def test_an_issue_this_box_starts_during_the_run_stays_with_it(
        self, forge: FakeGitLab, start: Callable[[str], None]
    ) -> None:
        started = _url("issues", 9)
        forge.on_put = lambda moved: start(started) if moved == _url("issues", 1) else None

        out = _run(forge, "--to", "kube-box", "--apply")

        assert forge.puts == [_url("issues", n) for n in (1, 2, 11, 12)]
        assert forge.items[BILLINGAPI, "issues", 9]["labels"] == [VM_BOX]
        assert Ticket.objects.get(issue_url=started).state != Ticket.State.IGNORED
        assert f"stays, this box is working it\t{started}" in out.splitlines()
        assert "4 item(s) moved" in out

    def test_apply_outside_an_admins_terminal_exits_2_and_writes_nothing(self, forge: FakeGitLab) -> None:
        with pytest.raises(SystemExit) as refused:
            _run(forge, "--to", "kube-box", "--apply", terminal=False)

        assert refused.value.code == 2
        assert forge.puts == []
        assert Ticket.objects.get(issue_url=_url("issues", 9)).state == Ticket.State.NOT_STARTED

    def test_a_label_gitlab_does_not_confirm_stops_the_hand_over_naming_the_issue(self, forge: FakeGitLab) -> None:
        forge.drops_writes = True

        with pytest.raises(CommandError, match=f"did not confirm {KUBE_BOX}.*{_url('issues', 1)}"):
            _run(forge, "--to", "kube-box", "--apply")

    @pytest.mark.parametrize("target", ["", "vm-box"])
    def test_a_target_that_is_no_other_box_refuses_before_any_write(self, forge: FakeGitLab, target: str) -> None:
        with pytest.raises(CommandError, match="another box"):
            _run(forge, "--to", target, "--apply")

        assert forge.puts == []

    def test_every_read_and_write_uses_the_bot_credential_never_the_owners(self, forge: FakeGitLab) -> None:
        _run(forge, "--to", "kube-box", "--apply")

        assert forge.puts
        assert {TRACKER, CLIENT} <= set(forge.tokens_by_project)
        assert forge.tokens_seen == {TOKENS["gitlab_factory_bot_token"]}

    def test_a_project_the_bot_cannot_read_is_named_and_fails_the_run_after_the_rest_was_done(
        self, forge: FakeGitLab
    ) -> None:
        forge.unreadable.add(TRACKER)
        out = StringIO()

        with pytest.raises(CommandError, match=TRACKER):
            _run(forge, "--to", "kube-box", "--apply", out=out)

        lines = out.getvalue().splitlines()
        assert forge.puts == [_url("issues", n) for n in (1, 2, 9, 11, 12)]
        assert any(line.startswith(f"could not read {TRACKER}\t") for line in lines)
        assert f"{OUTSIDE}\t{_elsewhere(CLIENT, 23)}" in lines

    @pytest.mark.parametrize("mode", [[], ["--apply"]])
    def test_a_box_no_factory_repo_has_a_label_for_refuses_before_any_write(
        self, forge: FakeGitLab, mode: list[str]
    ) -> None:
        with pytest.raises(CommandError, match=r"'kube-bx'.*it has: kube-box, vm-box$"):
            _run(forge, "--to", "kube-bx", *mode)

        assert forge.puts == []

    @pytest.mark.parametrize("without", [BILLINGAPI, FACTORY])
    def test_a_box_only_one_factory_repo_has_a_label_for_refuses_before_any_write(
        self, forge: FakeGitLab, without: str
    ) -> None:
        forge.project_labels[without].discard(KUBE_BOX)

        with pytest.raises(CommandError, match=rf"{re.escape(without)} has a factory:: label for; it has: vm-box$"):
            _run(forge, "--to", "kube-box", "--apply")

        assert forge.puts == []

    def test_a_write_that_fails_prints_what_moved_and_ends_as_a_command_error(self, forge: FakeGitLab) -> None:
        forge.fails_after_puts = 2
        out = StringIO()

        with pytest.raises(CommandError, match="500"):
            _run(forge, "--to", "kube-box", "--apply", out=out)

        lines = out.getvalue().splitlines()
        assert forge.puts == [_url("issues", 1), _url("issues", 2)]
        assert lines[:2] == [f"moved to {KUBE_BOX}\t{_url('issues', n)}" for n in (1, 2)]
        assert Ticket.objects.get(issue_url=_url("issues", 9)).state == Ticket.State.NOT_STARTED

    def test_a_write_the_forge_writer_refuses_ends_as_a_command_error_naming_the_refusal(
        self, forge: FakeGitLab
    ) -> None:
        with (
            patch(
                "teatree.forge_client.gitlab_issues.GitLabIssues.update",
                side_effect=ForgeWriteRefusedError("over the cap"),
            ),
            pytest.raises(CommandError, match="over the cap"),
        ):
            _run(forge, "--to", "kube-box", "--apply")

    def test_a_write_gitlab_does_not_confirm_puts_the_set_aside_tickets_back_so_a_rerun_lists_the_issue(
        self,
        forge: FakeGitLab,
    ) -> None:
        unstarted = Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url=_url("issues", 1))
        forge.drops_writes = True

        with pytest.raises(CommandError, match="did not confirm"):
            _run(forge, "--to", "kube-box", "--apply")

        unstarted.refresh_from_db()
        assert unstarted.state == Ticket.State.NOT_STARTED
        assert "ignored_from" not in (unstarted.extra or {})
        forge.drops_writes = False
        assert f"would move to {KUBE_BOX}\t{_url('issues', 1)}" in _run(forge, "--to", "kube-box").splitlines()

    @pytest.mark.parametrize("mode", [[], ["--apply"]])
    def test_a_repo_with_no_bot_credential_is_named_and_nothing_is_read_or_written(
        self, forge: FakeGitLab, mode: list[str]
    ) -> None:
        with pytest.raises(CommandError, match="gitlab_factory_bot_token"):
            _run(forge, "--to", "kube-box", *mode, tokens={**TOKENS, "gitlab_factory_bot_token": ""})

        assert forge.puts == []
        assert forge.tokens_seen == set()

    def test_a_box_with_no_valid_name_has_nothing_to_hand_over(self, forge: FakeGitLab) -> None:
        with (
            patch.object(get_overlay(FACTORY_OVERLAY).config, "factory_instance_name", ""),
            pytest.raises(CommandError, match="factory_instance_name"),
        ):
            _run(forge, "--to", "kube-box", "--apply")

        assert forge.puts == []
