import itertools
import json
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import ConfigSetting, DeferredQuestion, Ticket
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.core.overlay_loader import get_overlay
from teatree.forge_writes import audit_link
from teatree.forge_writes.policy import label_refusal
from teatree.forge_writes.request import classify
from teatree.loop.owner_card_composer import compose_pending
from teatree.ops.models import IntakeRefusalNotice
from teatree.ops.models.intake_refusal_notice import IntakeRefusalNoticeManager
from teatree.seam_default.overlay_settings import FORGE_WRITE_LABEL_ALLOWLIST
from teatree.started_tickets.intake_notice import IntakeNoticeScanner
from tests._admin_channel_kit import ADMIN_CHANNEL
from tests._followup_forge_kit import declare_setting
from tests._intake_kit import BILLINGAPI, OVERLAY, colleague_issue, scan_registered, scanner, set_posture
from tests._label_events_kit import label_event, label_history, registry

pytestmark = pytest.mark.usefixtures("factory_scene")

PRODUCT = "example-group/example-product"
TRACKER = "example-group/tracker"
OWNER_DM = "D0OWNER"


@pytest.fixture(autouse=True)
def _another_loop_has_its_label(monkeypatch: pytest.MonkeyPatch) -> None:
    declare_setting(monkeypatch, "INTAKE_FOREIGN_LOOP_LABELS", ("Auto-Dev-Bot",))


def _owner_dm_backend() -> MagicMock:
    stamps = itertools.count(1_800_000_000)
    backend = MagicMock()
    backend.open_dm.return_value = OWNER_DM
    backend.post_message.side_effect = lambda **_: {"ok": True, "ts": f"{next(stamps)}.000100"}
    backend.get_permalink.return_value = "https://acme.slack.example/archives/D0OWNER/p1800000000000100"
    return backend


class _RefusalNoticeCase(TestCase):
    def setUp(self) -> None:
        self.addCleanup(audit_link._pending.reset, audit_link._pending.set(()))
        registry("owner")
        self.enterContext(label_history([label_event("add", "owner")]))
        set_posture("allow")
        ConfigSetting.objects.set_value("send_proxy_allowlist", [f"gitlab:{BILLINGAPI}"])
        self.enterContext(patch("teatree.hooks._repo_visibility.slug_visibility", return_value=None))
        self.host = MagicMock(spec=CodeHostBackend)
        self.host.get_repo.return_value = {"id": 42}
        self.host.current_user.return_value = "owner"
        self.host.repo_for_issue_url.side_effect = lambda url: url.split("https://gitlab.com/", 1)[1].split("/-/", 1)[0]
        self.host.get_issue.side_effect = lambda url: {
            "web_url": url,
            "title": "Show the delivery date",
            "author": {"username": "owner"},
        }
        self.host.post_issue_comment.return_value = {"id": 71}
        self.host.list_issue_comments.return_value = []
        self.notice = IntakeNoticeScanner(host=self.host, overlay_name=OVERLAY, limit=10)
        self.issue = colleague_issue(81)

    def rows(self) -> IntakeRefusalNoticeManager:
        return IntakeRefusalNotice.objects

    def refuse(self, issue: dict | None = None) -> None:
        assert scan_registered(scanner(issue or self.issue, limit=10)) == []


class TestRefusalNotices(_RefusalNoticeCase):
    def test_a_foreign_loop_label_gets_one_card_across_two_passes(self) -> None:
        self.issue["labels"] = ["Auto-Dev-Bot"]
        for _ in range(2):
            self.refuse()
            self.notice.scan()

        assert self.rows().get().kind == "foreign_loop_label"

    def test_the_other_loops_labels_are_the_ones_the_instance_sets(self) -> None:
        self.issue["labels"] = ["Their-Own-Loop"]
        with patch.object(get_overlay(OVERLAY).config, "intake_foreign_loop_labels", ("Their-Own-Loop",)):
            self.refuse()
            self.notice.scan()

        assert self.rows().get().kind == "foreign_loop_label"

    def test_foreign_loop_on_an_inflight_ticket_still_gets_one_card(self) -> None:
        Ticket.objects.create(issue_url=self.issue["web_url"], overlay=OVERLAY)
        self.issue["labels"].append("Auto-Dev-Bot")
        self.refuse()
        self.notice.scan()
        row = self.rows().get()
        assert "already" in row.question.evidence["why"]
        assert row.question.dismissed_at is None

    def test_unrouted_tracker_is_refused_with_one_card(self) -> None:
        self.issue["web_url"] = f"https://gitlab.com/{TRACKER}/-/issues/81"
        self.refuse()
        self.notice.scan()
        row = self.rows().get()
        assert row.kind == "unrouted"
        options = [option.label for option in CardOption.parse_all(row.question.options_json)]
        assert options == ["ui", "api", "Several of them", "Leave it out"]

    def test_unreadable_assignee_is_refused_without_a_notice(self) -> None:
        self.issue["assignees"] = [{"id": 99}]
        self.refuse()
        assert self.rows().count() == 0

    def test_other_loop_label_remains_outside_the_write_allowlist(self) -> None:
        request = classify("PUT", f"projects/{PRODUCT.replace('/', '%2F')}/issues/81")
        assert "Auto-Dev-Bot" in label_refusal(request, {"add_labels": "Auto-Dev-Bot"}, FORGE_WRITE_LABEL_ALLOWLIST)


class TestEveryRefusalCardReachesTheAdminChannel(_RefusalNoticeCase):
    def test_every_refusal_card_is_posted_in_the_admin_channel(self) -> None:
        refusals = {
            "foreign_loop_label": {"labels": ["backend", "Auto-Dev-Bot"]},
            "unrouted": {"web_url": f"https://gitlab.com/{TRACKER}/-/issues/83"},
        }
        backend = _owner_dm_backend()
        for number, (kind, changes) in enumerate(refusals.items(), start=81):
            with self.subTest(kind):
                self.refuse(colleague_issue(number) | changes)
                self.notice.scan()

                assert drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=backend)[0] == 0
                report = compose_pending(
                    one_shot=lambda _facts: json.dumps(
                        {
                            "decide": "ask",
                            "question": "Which routing should the factory use?",
                            "why": "The factory needs the owner to choose a supported routing.",
                        }
                    )
                )
                assert report.composed == 1
                posted, _ = drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=backend)

                question = self.rows().get(kind=kind).question
                question.refresh_from_db()
                assert posted == 1
                assert question.audience == DeferredQuestion.Audience.ADMIN_QUESTION
                assert (question.slack_channel, bool(question.slack_ts)) == (ADMIN_CHANNEL, True)
                assert not question.audits.filter(action="withheld").exists()
        assert backend.post_message.call_count == len(refusals)
        backend.open_dm.assert_not_called()
