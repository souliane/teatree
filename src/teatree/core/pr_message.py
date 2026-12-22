from dataclasses import dataclass
from typing import Protocol

from teatree.utils.pr_ref import PrRef

#: A train or a queue commits the request's own title and description, so a join refuses text the gate did not scan.
TEXT_CHANGED_SINCE_SCAN = "its title or description changed after the merge-message scan, so the scan runs again first"


@dataclass(frozen=True, slots=True)
class PrMessage:
    """The PR/MR title and body a bound merge publishes as its commit message, and the web address the forge named."""

    title: str
    body: str
    url: str = ""

    def as_text(self) -> str:
        return f"{self.title}\n\n{self.body}" if self.body else self.title


class PrMessageReader(Protocol):
    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage | None: ...


def confirms_pr_url(reader: PrMessageReader, ref: PrRef, target: str) -> bool:
    message = reader.fetch_pr_message(slug=ref.slug, pr_id=ref.pr_id)
    return bool(message and message.url and message.url == target)
