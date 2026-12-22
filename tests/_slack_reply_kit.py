from dataclasses import dataclass

from teatree.types import RawAPIDict

OWNER = "U_OWNER"


@dataclass
class FakeMessaging:
    user_id: str = OWNER
    mentions_error: Exception | None = None
    identity_resolved: bool = True
    dm_channel: str = "D1"

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        if self.mentions_error is not None:
            raise self.mentions_error
        return []

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return f"https://slack.example.com/{channel}/{ts}"

    def open_dm(self, user_id: str) -> str:
        _ = user_id
        return self.dm_channel

    def auth_test(self) -> RawAPIDict:
        return {"ok": self.identity_resolved, "user_id": "U_BOT", "bot_id": "B_BOT"}
