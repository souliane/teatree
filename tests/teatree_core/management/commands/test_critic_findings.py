"""Read the recorded critic evidence for one commit from the public ticket command."""

import json
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from teatree.core.models import CriticVerdict, Ticket
from teatree.core.models.critic_finding import CriticFinding


class TestReadCriticFindings(TestCase):
    def test_exact_commit_keeps_historical_points_and_current_prechecks(self) -> None:
        ticket = Ticket.objects.create()
        head, other = "a" * 40, "b" * 40
        point = {"kind": "nit", "summary": "Name the return value", "file": "example.py", "line": 8}
        item = {"slug": "cleanliness", "status": "pass", "citation": "example.py:8", "points": [point]}
        CriticVerdict.objects.create(ticket=ticket, head_sha=head, transition="merge", items=[item])
        CriticFinding.objects.create(
            ticket=ticket, head_sha=head, transition="delivery", rubric_item="proof", detail="Missing receipt"
        )
        CriticFinding.objects.create(
            ticket=ticket, head_sha=other, transition="delivery", rubric_item="scope", detail="Different commit"
        )

        output = StringIO()
        call_command("ticket", "critic-findings", head.upper(), "--json", stdout=output)
        result = json.loads(output.getvalue())

        assert result["head_sha"] == head
        assert [row["detail"] for row in result["findings"]] == ["Missing receipt"]
        [verdict] = result["verdicts"]
        assert verdict["ticket_id"] == ticket.pk
        [actual] = verdict["items"][0]["points"]
        assert actual["summary"] == point["summary"]
        assert actual["id"] == f"{head}:cleanliness:1"

    def test_clean_verdict_and_unjudged_commit_are_distinguishable(self) -> None:
        ticket = Ticket.objects.create()
        head = "c" * 40
        item = {"slug": "test_value", "status": "pass", "citation": "tests/example.py"}
        CriticVerdict.objects.create(ticket=ticket, transition="merge", head_sha=head, items=[item])

        output = StringIO()
        call_command("ticket", "critic-findings", head, "--json", stdout=output)
        assert json.loads(output.getvalue())["verdicts"][0]["items"][0]["status"] == "pass"
        with self.assertRaisesMessage(CommandError, "No critic evidence recorded"):
            call_command("ticket", "critic-findings", "d" * 40)

    def test_a_finding_recorded_with_uppercase_hex_is_visible_in_the_terminal(self) -> None:
        ticket = Ticket.objects.create()
        head = "e" * 40
        CriticFinding.objects.create(
            ticket=ticket, head_sha=head.upper(), rubric_item="proof", detail="Missing evidence"
        )
        display = StringIO()

        call_command("ticket", "critic-findings", head, stderr=display)

        assert "Missing evidence" in display.getvalue()

    def test_a_short_or_blank_commit_never_selects_the_latest_verdict(self) -> None:
        for value in ("", "abcdef"):
            with self.subTest(value=value), self.assertRaisesMessage(CommandError, "full commit SHA"):
                call_command("ticket", "critic-findings", value)
