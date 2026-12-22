"""What the merge sweep tells the owner names a merge request only from the overlay the message is sent under."""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import PullRequest, Ticket
from teatree.loop.scanners.pr_sweep_adapters import SlackMergeNotifier

_SLUG = "acme/web"
_MR = f"https://gitlab.com/{_SLUG}/-/merge_requests/97"
_TITLE = "Show the delivery date on the summary page"


class TestASweepFlag(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-acme", issue_url=f"https://gitlab.com/{_SLUG}/-/issues/709", extra={"issue_title": _TITLE}
        )
        PullRequest.objects.create(ticket=ticket, url=_MR, repo=_SLUG, iid="97")

    def _flag_under(self, overlay: str) -> str:
        sent: list[str] = []
        with (
            patch.dict("os.environ", {"T3_OVERLAY_NAME": overlay}),
            patch("teatree.core.notify.notify_user", side_effect=lambda text, **_: sent.append(text)),
        ):
            SlackMergeNotifier(backend=None).flag(slug=_SLUG, pr_id=97, reason="conflict", url=_MR)
        [text] = sent
        return text

    def test_sent_under_another_overlay_it_names_the_merge_request_without_its_title(self) -> None:
        assert _TITLE not in self._flag_under("t3-globex")

    def test_sent_under_the_merge_requests_overlay_it_names_it_by_its_title(self) -> None:
        assert _TITLE in self._flag_under("t3-acme")
