"""A commit lookup uses the same item interpretation as the critic gate."""

import json
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import CriticVerdict, Ticket
from teatree.core.models.critic_verdict import CriticItemVerdict


class TestTheCommitLookupReadsTheModelsVerdict(TestCase):
    def test_the_read_uses_the_models_interpretation_even_when_the_stored_items_differ(self) -> None:
        head = "c" * 40
        CriticVerdict.objects.create(ticket=Ticket.objects.create(), transition="merge", head_sha=head, items=[])
        interpreted = CriticItemVerdict("test_value", "instrumentation_gap", "No recorded citation")
        output = StringIO()

        with patch.object(CriticVerdict, "item_verdicts", return_value=[interpreted]):
            call_command("ticket", "critic-findings", head, "--json", stdout=output)

        assert json.loads(output.getvalue())["verdicts"][0]["items"] == [interpreted.as_dict()]
