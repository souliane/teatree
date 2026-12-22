from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.answering_phase_block import answering_phase_lines
from teatree.agents.reactive_envelope_recorders import _maybe_file_work_item
from teatree.core.answering.work_item_filing import WorkItemFilingError, file_work_item, filing_repo
from teatree.core.models import Session, Task, Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.work_item_routing import ABOUT_FACTORY, choose_filing_repo, flagged_filing_repo
from teatree.types import RawAPIDict
from tests._factory_label_forge_kit import FACTORY as FACTORY_PROJECT

pytestmark = pytest.mark.usefixtures("factory_scene")

_PRODUCT = "example-group/example-product"
_CORE_OVERLAY_REPO = "core-owner/core-repo"


class TestWorkItemRouting:
    @pytest.mark.django_db
    def test_a_scopeless_ticket_in_a_gitless_image_still_belongs_to_the_factory(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(get_overlay(FACTORY_OVERLAY).config, "workspace_repos", [FACTORY_PROJECT])
        monkeypatch.setattr("teatree.paths.teatree_source_root", lambda: tmp_path)

        assert Ticket.creation_overlay("") == FACTORY_OVERLAY


class _RecordingHost:
    forge = "gitlab"

    def __init__(self) -> None:
        self.filed_in: list[str] = []

    def search_open_issues(self, **_: object) -> list[RawAPIDict]:
        return []

    def create_issue(self, *, repo: str, **_: object) -> RawAPIDict:
        self.filed_in.append(repo)
        return {"web_url": f"https://gitlab.com/{repo}/-/issues/1"}


def answering_task(overlay: str) -> Task:
    ticket = Ticket.objects.create(overlay=overlay)
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="answering")


def _file(
    body: str, host: _RecordingHost, *, overlay: str = "t3-teatree", repo: str = _PRODUCT, **envelope: object
) -> str:
    task = answering_task(overlay)
    # The outbound leak gate probes forge visibility over the network; where the issue goes is decided before it.
    with patch("teatree.core.answering.work_item_filing.route_forge_write", side_effect=lambda **kw: kw["text"]):
        filed = file_work_item(
            task,
            {"title": "Owner request", "body": body, **envelope},
            host=host,
            repo_for=lambda title, body: filing_repo(overlay, title, body) if overlay == "t3-teatree" else repo,
        )
    return filed.url if filed else ""


class TestAnOwnerRequestIsFiledWhereTheWorkIs(TestCase):
    def test_files_into_the_repo_the_request_names(self) -> None:
        for body, expected in [
            ("The filer in src/teatree/core/answering/ picks the wrong repo.", FACTORY_PROJECT),
            ("The example-factory worker loses Slack replies.", FACTORY_PROJECT),
            ("example-product rejects a valid discount code.", _PRODUCT),
        ]:
            with self.subTest(body=body):
                host = _RecordingHost()

                url = _file(body, host)

                assert host.filed_in == [expected]
                assert url.startswith(f"https://gitlab.com/{expected}/")

    def test_refuses_and_files_nothing_when_the_repo_cannot_be_decided(self) -> None:
        for body in ["Make the amount field optional.", "teatree breaks example-client builds."]:
            with self.subTest(body=body):
                host = _RecordingHost()

                with pytest.raises(WorkItemFilingError, match="cannot tell which repo"):
                    _file(body, host)

                assert host.filed_in == []

    def test_attaching_to_an_existing_issue_is_unaffected(self) -> None:
        host = _RecordingHost()
        existing = f"https://gitlab.com/{_PRODUCT}/-/issues/7"

        filed = file_work_item(
            answering_task("t3-teatree"),
            {"existing_issue_url": existing},
            host=host,
            repo_for=lambda *_: _PRODUCT,
        )

        assert filed is not None
        assert filed.url == existing
        assert host.filed_in == []

    def test_another_overlay_files_where_it_always_did(self) -> None:
        for body in [
            "The filer in src/teatree/core/answering/ picks the wrong repo.",
            "example-product rejects a valid discount code.",
            "Make the amount field optional.",
        ]:
            with self.subTest(body=body):
                host = _RecordingHost()

                _file(body, host, overlay="t3-another", repo=_CORE_OVERLAY_REPO)

                assert host.filed_in == [_CORE_OVERLAY_REPO]


class TestAnInstructionAboutTheFactoryNeedsNoRepoName(TestCase):
    def test_a_flagged_request_naming_no_repo_is_filed_in_the_factory(self) -> None:
        host = _RecordingHost()

        _file("Send the weekly report on Mondays.", host, about_factory=True)

        assert host.filed_in == [FACTORY_PROJECT]

    def test_a_flagged_request_naming_a_product_repo_asks_which_one(self) -> None:
        host = _RecordingHost()

        with pytest.raises(WorkItemFilingError, match="cannot tell which repo"):
            _file("example-product must show the opening hours.", host, about_factory=True)

        assert host.filed_in == []

    def test_a_flag_that_is_not_true_does_not_route_to_the_factory(self) -> None:
        for flag in ("true", 1, None):
            with self.subTest(flag=flag), pytest.raises(WorkItemFilingError, match="cannot tell which repo"):
                _file("Make the amount field optional.", _RecordingHost(), about_factory=flag)

    def test_another_overlay_ignores_the_flag(self) -> None:
        host = _RecordingHost()

        _file("Send fewer reports.", host, overlay="t3-another", repo=_CORE_OVERLAY_REPO, about_factory=True)

        assert host.filed_in == [_CORE_OVERLAY_REPO]


class TestTheRecorderFilesAFlaggedWorkItem(TestCase):
    def _record(self, work_item: RawAPIDict) -> tuple[_RecordingHost, str]:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="answering")
        host = _RecordingHost()
        with (
            patch("teatree.agents.reactive_envelope_recorders._resolved_code_host", return_value=host),
            patch("teatree.core.answering.work_item_filing.route_forge_write", side_effect=lambda **kw: kw["text"]),
        ):
            outcome = _maybe_file_work_item(task, {"work_item": work_item}, phase="answering")
        assert outcome is not None
        return host, outcome.failure

    def test_the_flag_survives_the_envelope_and_files_in_the_factory(self) -> None:
        host, failure = self._record({"title": "Repair first", "body": "Fix before asking.", "about_factory": True})

        assert failure == ""
        assert host.filed_in == [FACTORY_PROJECT]


class TestTheAnsweringBriefOffersTheFactoryFlag(TestCase):
    def _brief(self, overlay: str, *, implies_work: bool = True) -> str:
        ticket = Ticket.objects.create(overlay=overlay, extra={"slack_answer": {"implies_work": implies_work}})
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="answering")
        return "\n".join(answering_phase_lines(task))

    def test_a_factory_request_that_implies_work_is_told_about_the_flag(self) -> None:
        assert '"about_factory": true' in self._brief("t3-teatree")

    def test_another_overlays_brief_does_not_mention_it(self) -> None:
        assert "about_factory" not in self._brief("t3-another")

    def test_a_request_that_implies_no_work_is_not_told_about_it(self) -> None:
        assert "about_factory" not in self._brief("t3-teatree", implies_work=False)


class TestTheRoutingHooksCoreAsks(TestCase):
    def test_a_request_naming_the_factory_is_filed_in_the_factory(self) -> None:
        assert choose_filing_repo("Slack replies", "The example-factory worker loses Slack replies.") == FACTORY_PROJECT

    def test_a_request_naming_no_repo_cannot_be_placed(self) -> None:
        with pytest.raises(WorkItemFilingError, match="cannot tell which repo"):
            choose_filing_repo("Make the amount optional", "The field should not be required.")

    def test_only_this_overlays_true_flag_routes_to_the_factory(self) -> None:
        envelope = {"title": "Message me less", "body": "", ABOUT_FACTORY: True}

        assert flagged_filing_repo(FACTORY_OVERLAY, envelope) == FACTORY_PROJECT
        assert flagged_filing_repo("t3-another", envelope) is None
        assert flagged_filing_repo(FACTORY_OVERLAY, {**envelope, ABOUT_FACTORY: "true"}) is None
