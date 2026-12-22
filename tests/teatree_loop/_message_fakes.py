"""A fake chat message the review-done tests share: what ``fetch_message`` returns for any channel and timestamp."""

from dataclasses import dataclass, field

from teatree.types import RawAPIDict


@dataclass
class FetchesOneMessage:
    message: RawAPIDict = field(default_factory=dict)

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        _ = (channel, ts)
        return self.message
