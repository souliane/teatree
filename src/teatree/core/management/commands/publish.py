"""``t3 <overlay> publish`` — the one sanctioned write of a PR title, a PR body, an issue body or a comment.

The text is scanned, written through the send-proxy, read back from the forge and scanned again; a text that
is not provably clean live exits 1. A PR title or body first gets its title as line 1 and the overlay's check.
A closing keyword is refused unless ``--closes REF`` names that ref.
A PR body whose live text carries one ``Carries:`` line declares its merge round: the named member tickets freeze.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.core.merge.head_overlap import parse_carries, record_published_round
from teatree.core.publishing.host import CodeHostPublishHost, build_publish_host
from teatree.core.publishing.publish import PublishKind, PublishRefusedError, PublishRequest, publish_text
from teatree.core.review.mr_text import MrTextRefusedError
from teatree.core.review.mr_text_publish import MrTextWriter

_TARGET = Annotated[str, typer.Argument(help="The PR or issue URL to write.")]
_BODY_FILE = Annotated[Path, typer.Option("--body-file", help="File holding the text to publish.")]
_CLOSES = Annotated[
    list[str] | None,
    typer.Option("--closes", help="A ref the text may close (#N, slug#N or an issue URL); repeatable."),
]


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """``t3 <overlay> publish`` group root."""

    @command(name="pr-body")
    def pr_body(self, target: _TARGET, body_file: _BODY_FILE, closes: _CLOSES = None) -> str:
        """Replace a PR body with BODY_FILE under the PR's title, checked by its overlay, read back and rescanned."""
        text = self._read(body_file)
        live = self._refusing(
            lambda host: MrTextWriter.owned(target, host).publish_description(text, closes=tuple(closes or ())), target
        )
        return self._published(PublishKind.PR_BODY, target, live) + self._declare_round(target, live)

    @command(name="pr-title")
    def pr_title(
        self, target: _TARGET, title: Annotated[str, typer.Option("--title", help="The new PR title, one line.")]
    ) -> str:
        """Replace a PR title with TITLE, the body's first line with it, checked by its overlay and read back."""
        live = self._refusing(lambda host: MrTextWriter.owned(target, host).publish_title(title), target)
        return self._published(PublishKind.PR_TITLE, target, live)

    @command(name="issue-body")
    def issue_body(self, target: _TARGET, body_file: _BODY_FILE, closes: _CLOSES = None) -> str:
        """Replace an issue body with the scanned, read-back text of BODY_FILE."""
        return self._publish(PublishKind.ISSUE_BODY, target, body_file, closes)

    @command()
    def comment(self, target: _TARGET, body_file: _BODY_FILE, closes: _CLOSES = None) -> str:
        """Post BODY_FILE as a comment on a PR or issue, scanned before and after the write."""
        return self._publish(PublishKind.COMMENT, target, body_file, closes)

    def _publish(self, kind: PublishKind, target: str, body_file: Path, closes: list[str] | None) -> str:
        text = self._read(body_file)
        request = PublishRequest(kind=kind, target=target, text=text, closes=tuple(closes or ()))
        live = self._refusing(lambda host: publish_text(request, host, code_host=host.backend).text, target)
        return self._published(kind, target, live)

    def _read(self, body_file: Path) -> str:
        try:
            return body_file.read_text(encoding="utf-8")
        except OSError as exc:
            self.stderr.write(f"  refused: {exc}")
            raise SystemExit(1) from exc

    def _refusing(self, write: Callable[[CodeHostPublishHost], str], target: str) -> str:
        try:
            return write(build_publish_host(target))
        except (PublishRefusedError, MrTextRefusedError) as exc:
            self.stderr.write(f"  refused: {exc}")
            raise SystemExit(1) from exc

    @staticmethod
    def _published(kind: PublishKind, target: str, live: str) -> str:
        return f"published {kind.value} to {target} ({len(live)} chars, read back and rescanned clean)"

    @staticmethod
    def _declare_round(carrier_url: str, live_text: str) -> str:
        member_urls = parse_carries(live_text)
        if record_published_round(carrier_url=carrier_url, member_urls=member_urls):
            return f"; froze {len(member_urls)} member PR(s)" if member_urls else ""
        return "; the Carries line names members but no ticket tracks this PR: nothing frozen" if member_urls else ""
