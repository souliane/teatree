"""Transient-vs-verdict authorship classification for ``review_request_merge_react`` (F5.2).

``_is_self_authored`` is tri-state:

* ``True``  — author RESOLVED to a user identity → close the row (self-authored).
* ``False`` — author resolved to someone else → the colleague react path proceeds.
* ``None``  — author lookup FAILED (raised or empty) → skip the tick WITHOUT
    stamping ``done_at`` so a later tick retries. A transient forge read must
    never permanently close a colleague's merged review-request.
"""

from dataclasses import dataclass

import pytest
from django.utils import timezone

from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import ReviewRequestPost
from teatree.loop.dispatch_tables import STATUSLINE_ZONE_BY_KIND
from teatree.loop.scanners.review_request_merge_react import _is_self_authored, react_merge_on_post
from tests.teatree_core._on_behalf_gate_helpers import disable_on_behalf_gate

_USER = "souliane"
_COLLEAGUE = "a-colleague"
_MR_URL = "https://github.com/o/r/pull/7"
_AUTHORSHIP_UNREADABLE = "review_request_merge_react.authorship_unreadable"
_CHANNEL = "C0DEMOCHAN1"
_THREAD_TS = "1780473000.000100"


@pytest.fixture(autouse=True)
def _gate_off(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    disable_on_behalf_gate(tmp_path_factory, monkeypatch)


@dataclass
class _Host:
    author: str = ""
    user: str = _USER
    raise_on_author: Exception | None = None

    def current_user(self) -> str:
        return self.user

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        if self.raise_on_author is not None:
            raise self.raise_on_author
        return self.author


class TestIsSelfAuthoredTriState:
    def test_resolved_self_returns_true(self) -> None:
        assert _is_self_authored(_MR_URL, _Host(author=_USER), (_USER,)) is True

    def test_resolved_colleague_returns_false(self) -> None:
        assert _is_self_authored(_MR_URL, _Host(author=_COLLEAGUE), (_USER,)) is False

    def test_empty_author_is_unresolved_none(self) -> None:
        # Previously this returned True (fail-closed → permanent close). F5.2:
        # an empty author is a lookup failure, not a verdict → None (skip/retry).
        assert _is_self_authored(_MR_URL, _Host(author=""), (_USER,)) is None

    def test_raised_lookup_is_unresolved_none(self) -> None:
        host = _Host(author="", raise_on_author=RuntimeError("github 500"))
        assert _is_self_authored(_MR_URL, host, (_USER,)) is None

    def test_the_current_credential_is_self(self) -> None:
        host = _Host(author=_USER, user=_USER)

        assert _is_self_authored(_MR_URL, host, ()) is True

    def test_no_host_returns_none(self) -> None:
        assert _is_self_authored(_MR_URL, None, (_USER,)) is None


@dataclass
class _RecordingSlack:
    reactions: list[dict[str, str]] | None = None

    def __post_init__(self) -> None:
        self.reactions = []

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False):
        assert self.reactions is not None
        self.reactions.append({"channel": channel, "ts": ts, "emoji": emoji})
        return {"ok": True}


def _seed() -> ReviewRequestPost:
    return ReviewRequestPost.objects.create(
        mr_url=_MR_URL,
        slack_channel_id=_CHANNEL,
        slack_thread_ts=_THREAD_TS,
        created_at=timezone.now(),
        done_at=None,
    )


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestReactMergeOnPostTransientSkip:
    def _held(self, host: _Host, identities: tuple[str, ...]) -> None:
        post = _seed()
        slack = _RecordingSlack()

        signal = react_merge_on_post(post, slack, host=host, identities=identities)

        assert signal is not None
        assert STATUSLINE_ZONE_BY_KIND[signal.kind] == "action_needed"
        assert (signal.kind, signal.payload["mr_url"]) == (_AUTHORSHIP_UNREADABLE, _MR_URL)
        assert slack.reactions == []
        post.refresh_from_db()
        assert post.done_at is None

    def test_unresolved_author_holds_the_row_open_and_says_so(self) -> None:
        self._held(_Host(author="", user=_USER), (_USER,))

    def test_raised_lookup_holds_the_row_open_and_says_so(self) -> None:
        self._held(_Host(author="", raise_on_author=RuntimeError("boom"), user=_USER), (_USER,))

    def test_a_colleague_request_with_no_owner_named_holds_the_reaction_and_says_so(self) -> None:
        self._held(_Host(author="colleague", user=_USER), ())

    def test_resolved_self_closes_the_row(self) -> None:
        _ = PrOpenState  # imported for parity with the scanner's state model
        post = _seed()
        slack = _RecordingSlack()
        host = _Host(author=_USER, user=_USER)

        signal = react_merge_on_post(post, slack, host=host, identities=(_USER,))

        assert signal is not None
        assert signal.kind == "review_request_merge_react.self_authored"
        assert slack.reactions == []
        post.refresh_from_db()
        assert post.done_at is not None
