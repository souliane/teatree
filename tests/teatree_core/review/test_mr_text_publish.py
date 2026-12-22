"""A merge request's text reaches the forge only through the one finish: its title as line 1, then the overlay's check.

Only the forge is stubbed; the finish, the validator, the publish scan and the commands run for real.
"""

from contextlib import suppress
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.core.models import PullRequest, Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.core.pr_message import PrMessage
from teatree.core.publishing.publish import PublishKind
from tests._declared_repos import declare, entry
from tests._send_gate import allow_forge_repos
from tests.teatree_core.publishing._recording_host import SELF_LOGIN, FakeCodeHost

pytestmark = pytest.mark.django_db

_SLUG = "example-group/example-product"
_PR_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/41"
_TITLE = "fix: add a retry to the export job"
_WHAT_FIRST = "## What\nThe export job retries a failed upload.\n\n## Why\nUploads fail now and then."


@pytest.fixture(autouse=True)
def _a_repo_whose_ci_checks_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_, **__: False)
    declare(monkeypatch, [entry("example-product", _SLUG, enforces_mr_metadata=True)])
    allow_forge_repos(f"gitlab:{_SLUG}")


class _OpenMergeRequest:
    def __init__(self, *, title: str | None, body: str | None = "") -> None:
        self.live: dict[PublishKind, str | None] = {PublishKind.PR_TITLE: title, PublishKind.PR_BODY: body}
        self.writes: list[tuple[PublishKind, str]] = []
        self.backend = FakeCodeHost(author=SELF_LOGIN)

    def write(self, kind: PublishKind, target: str, text: str) -> str:
        assert target == _PR_URL
        self.writes.append((kind, text))
        self.live[kind] = text
        return "handle"

    def read_back(self, kind: PublishKind, target: str, handle: str) -> str | None:
        del target, handle
        return self.live[kind]

    def read_pr_text(self, target: str) -> PrMessage | None:
        del target
        title, body = self.live[PublishKind.PR_TITLE], self.live[PublishKind.PR_BODY]
        return None if title is None or body is None else PrMessage(title=title, body=body)


def _accepted(title: str, description: str) -> bool:
    return get_overlay().validate_pr(title, description, repo=_SLUG)["errors"] == []


def _publish(host: _OpenMergeRequest, *args: str) -> str:
    err = StringIO()
    with patch("teatree.core.management.commands.publish.build_publish_host", return_value=host), suppress(SystemExit):
        call_command("publish", *args, stderr=err)
    return err.getvalue()


def _body_file(tmp_path: Path) -> str:
    path = tmp_path / "body.md"
    path.write_text(_WHAT_FIRST, encoding="utf-8")
    return str(path)


class TestABodyOpeningOnItsFirstSectionGetsItsTitleBack:
    def test_publish_pr_body_puts_the_live_title_first_and_passes_the_overlays_check(self, tmp_path: Path) -> None:
        host = _OpenMergeRequest(title=_TITLE)

        assert _publish(host, "pr-body", _PR_URL, "--body-file", _body_file(tmp_path)) == ""

        [(kind, published)] = host.writes
        assert kind is PublishKind.PR_BODY
        assert published.splitlines()[0] == _TITLE
        assert "The export job retries a failed upload." in published
        assert _accepted(_TITLE, published)

    def test_publish_pr_title_carries_the_descriptions_first_line_with_it(self) -> None:
        retitled = "feat: add a retry and a timeout to the export job"
        host = _OpenMergeRequest(title=_TITLE, body=f"{_TITLE}\n\n{_WHAT_FIRST}")

        assert _publish(host, "pr-title", _PR_URL, "--title", retitled) == ""

        assert [kind for kind, _ in host.writes] == [PublishKind.PR_TITLE, PublishKind.PR_BODY]
        published = host.live[PublishKind.PR_BODY]
        assert published.splitlines()[0] == retitled
        assert _TITLE not in published
        assert _accepted(retitled, published)

    def test_a_retitle_whose_live_title_cannot_be_read_is_refused_and_nothing_is_written(self) -> None:
        host = _OpenMergeRequest(title=None, body=f"{_TITLE}\n\n{_WHAT_FIRST}")

        refusal = _publish(host, "pr-title", _PR_URL, "--title", "feat: add a retry and a timeout to the export job")

        assert "could not be read" in refusal
        assert host.writes == []

    def test_a_title_the_overlay_refuses_is_named_and_nothing_is_written(self, tmp_path: Path) -> None:
        host = _OpenMergeRequest(title="Add a retry to the export job")

        refusal = _publish(host, "pr-body", _PR_URL, "--body-file", _body_file(tmp_path))

        assert "Add a retry to the export job" in refusal
        assert host.writes == []


class TestTheTicketsOwnDescriptionWithNoCheckout:
    def test_a_description_given_with_no_checkout_is_finished_and_checked_before_it_is_published(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.PR_OPENED)
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=_PR_URL, repo=_SLUG, iid="41")
        host = _OpenMergeRequest(title=_TITLE)

        with patch("teatree.core.management.commands._note_commands.build_publish_host", return_value=host):
            call_command("ticket", "pr-description", str(ticket.pk), "--body", _WHAT_FIRST)

        [(kind, published)] = host.writes
        assert kind is PublishKind.PR_BODY
        assert published.splitlines()[0] == _TITLE
        assert _accepted(_TITLE, published)
