"""The decision model reads a failure no rule could name, scrubbed, or withholds it when it shows a credential."""

from django.test import TestCase

from teatree.agents.decision import UNCLEAR, Kind
from teatree.core.modelkit.gate_registry import RULE_DECIDED, get_resolver
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows, trusted
from tests._owner_aliases import register_owner_aliases
from tests.factories import record_test_plan

_UNNAMED = "the export stopped: password=hunt3r and nothing else was printed"
_SHOWING = "the export stopped: password=hunter2-long-enough and nothing else was printed"
_CRASH = "Traceback (most recent call last):\nException: boom"


class TestAFailureNoRuleNamesIsReadBesideTheRule(TestCase):
    def setUp(self) -> None:
        register_owner_aliases("owner")

    def _fail(self, issue_url: str, error: str) -> TaskAttempt:
        ticket = Ticket.objects.create(overlay="test", issue_url=issue_url)
        record_test_plan(ticket)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        with self.captureOnCommitCallbacks(execute=True):
            return TaskAttempt.objects.create(task=task, exit_code=1, error=error)

    def test_the_model_reads_the_failure_of_his_own_work_without_its_credentials(self) -> None:
        with (
            trusted(Kind.FAILURE_FAMILY),
            DecisionModelStub(choosing("4", {"4": 0.8})).serving("yes") as model,
        ):
            attempt = self._fail("https://gitlab.com/owner/tools/-/issues/3", _UNNAMED)

        assert attempt.failure_kind == "unclassified"
        (body,) = model.bodies
        assert "hunt3r" not in body["state"]
        assert body["state"].startswith("The failure the run recorded:\nthe export stopped: password=<redacted>")
        (row,) = recorded_rows()
        assert (row["kind"], row["used"], row["llm_choice"], row["model_choice"]) == ("failure_family", "rule", 5, 4)

    def test_a_failure_showing_a_credential_value_is_recorded_as_withheld_and_never_sent(self) -> None:
        with (
            trusted(Kind.FAILURE_FAMILY),
            DecisionModelStub(choosing("4", {"4": 0.8})).serving("yes") as model,
        ):
            attempt = self._fail("https://gitlab.com/owner/tools/-/issues/6", _SHOWING)

        assert attempt.failure_kind == "unclassified"
        assert model.bodies == []
        (row,) = recorded_rows()
        assert (row["kind"], row["used"], row["model_choice"], row["error"]) == (
            "failure_family",
            "rule",
            None,
            "withheld",
        )

    def test_a_failure_a_rule_names_or_of_another_repositorys_work_is_never_sent(self) -> None:
        with DecisionModelStub(choosing("4", {"4": 0.8})).serving("assess") as model:
            self._fail("https://gitlab.com/owner/tools/-/issues/4", _CRASH)
            self._fail("https://gitlab.com/company/app/-/issues/5", _UNNAMED)

        assert model.bodies == []
        assert recorded_rows() == []


class TestAToolNamedInProseIsAskedWithAChoiceThatFitsIt(TestCase):
    def test_the_rule_records_the_tool_or_process_choice_and_both_choices_are_sent(self) -> None:
        register_owner_aliases("owner")
        finding = "Retried by the factory; please double-check the migration."
        with DecisionModelStub(choosing("2", {"2": 0.9})).serving("assess") as model:
            get_resolver(RULE_DECIDED)(
                "machinery_term", finding, "owner/tools", "https://gitlab.com/owner/tools/-/merge_requests/7"
            )

        (body,) = model.bodies
        criteria = body["questions"]["decision"]["criteria"]
        (row,) = recorded_rows()
        assert body["state"].endswith("Retried by [[the factory]]; please double-check the migration.")
        assert list(criteria)[row["llm_choice"] - 1] == "tool or process"
        assert criteria == {
            "code reference": "It names a file, function, setting, feature or behaviour of the code under review, "
            "or a product the code works with.",
            "tool or process": "It names a tool, assistant, bot or process that wrote, suggested, reviewed or acts on "
            "the change, even in plain prose.",
            UNCLEAR: "None of the other answers plainly fits.",
        }
