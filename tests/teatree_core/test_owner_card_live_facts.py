"""A card built from recorded facts names what it is about."""

import io

from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import DeferredQuestion, PullRequest, Session, Task, TaskAttempt, Ticket
from teatree.core.owner_question_message import render_text, shown_problems_for

_ISSUE = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/37"
_OPEN_MR = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/96"
_TITLE = "Record each export in a log the dashboard reads"

#: The stop of a task on a ticket whose item is closed.
_STOP = {
    "needs_user_input": True,
    "user_input_reason": (
        "Most of this export work landed and you closed its item; should the leftover log part get a new item, "
        "or stop here?"
    ),
    "user_input_kind": "product_scope",
    "user_input_checked": [
        "The item was closed when most of its work landed.",
        "The branch adds an export log main lacks.",
        "It conflicts with main in 3 files.",
    ],
    "user_input_card": {
        "why": "Reviews keep holding this branch because it no longer merges with main.",
        "blocker": "Only you can say whether the leftover part is still wanted.",
    },
}

#: A card recorded through `questions record`.
_RECORD = (
    "The print key opens one printer only, so which printer should it open?",
    "--decision",
    "credentials",
    "--checked",
    "The key was made for the front desk printer.",
    "--checked",
    "The second printer has no key of its own.",
    "--why",
    "Labels wait at the second printer, and who may hold the print key is yours to decide.",
    "--blocker",
    "Only the owner decides who may hold the print key.",
)


def _record(*args: str) -> tuple[int, str]:
    err = io.StringIO()
    try:
        call_command("questions", "record", *args, stdout=io.StringIO(), stderr=err)
    except SystemExit as exit_:
        return int(exit_.code or 0), err.getvalue()
    return 0, err.getvalue()


class TestACardNamesTheMergeRequestOfItsTicket(TestCase):
    def test_the_stop_is_recorded_naming_the_open_merge_request_by_title_and_link(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=_ISSUE, extra={"issue_title": _TITLE})
        PullRequest.objects.create(ticket=ticket, url=_OPEN_MR, repo="example-group/tooling/example-factory", iid="96")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        TaskAttempt.objects.create(task=task, result=_STOP)

        task.complete()

        row = DeferredQuestion.objects.get(parked_task=task)
        ref, subject = render_text(row).splitlines()[:2]
        assert ref.startswith(f"ref: question {row.pk} · ")
        assert subject == f"<{_OPEN_MR}|{_TITLE}>"
        assert "If you do not answer" not in render_text(row)
        assert shown_problems_for(row) == []


class TestCard1652IsRefusedUntilItNamesItsSubject(TestCase):
    def test_without_a_subject_it_is_refused_and_with_one_it_names_it_first(self) -> None:
        refused, err = _record(*_RECORD)
        recorded, _err = _record(*_RECORD, "--subject-title", "The print key of the second printer")

        assert refused == 2
        assert "the card names no subject" in err
        assert recorded == 0
        row = DeferredQuestion.objects.get()
        assert render_text(row).splitlines()[1] == "About: The print key of the second printer"
        assert shown_problems_for(row) == []
