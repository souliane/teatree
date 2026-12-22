"""Tests for teatree.backends.slack.reactions."""

from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from teatree.backends.slack import reactions as slack_reactions
from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.reactions import (
    _iter_pr_permalinks,
    add_reaction,
    add_reaction_verified,
    add_reactions_for_transition,
)
from teatree.backends.slack.routing import OwnerDmOnlyError
from teatree.core.models import OutboundClaim
from teatree.core.overlay import DEFAULT_TRANSITION_EMOJIS
from teatree.utils.url_slug import SlackPermalink


@pytest.mark.usefixtures("db")
class TestRoutedReactions:
    @pytest.mark.parametrize(("error", "sends"), [("is_archived", 1), ("internal_error", 2)])
    def test_routed_reactions_preserve_the_reason_across_ticks(self, error: str, sends: int) -> None:
        backend = SlackBotBackend(bot_token="xoxb-test", user_token="xoxp-test")
        with (
            patch.object(backend, "get", return_value={"ok": True, "message": {}}),
            patch.object(backend, "_post", return_value={"ok": False, "error": error}) as wire,
            patch.object(backend, "_own_identity", return_value=None),
        ):
            for _tick in range(2):
                assert backend.react_routed(channel="C9", ts="1.0", emoji="merge")["error"] == error
        assert wire.call_count == sends
        claims = OutboundClaim.objects.filter(idempotency_key=OutboundClaim.reaction_key("C9", "1.0", "merge"))
        assert list(claims.values_list("drift_reason", flat=True)) == ([f"refused: {error}"] if sends == 1 else [])


class TestParsePermalink:
    def test_extracts_channel_and_inserts_ts_dot(self) -> None:
        assert SlackPermalink.parse("https://team.slack.com/archives/C0123/p1700000000000100") == SlackPermalink(
            "C0123",
            "1700000000.000100",
        )

    def test_returns_none_on_empty(self) -> None:
        assert SlackPermalink.parse("") is None

    def test_returns_none_when_no_archive_segment(self) -> None:
        assert SlackPermalink.parse("https://team.slack.com/messages/C0123/p1700000000000100") is None

    def test_returns_none_when_ts_too_short(self) -> None:
        assert SlackPermalink.parse("https://team.slack.com/archives/C0123/p12345") is None

    def test_handles_thread_reply_with_query_string(self) -> None:
        permalink = (
            "https://team.slack.com/archives/C0DEMOCHAN1/p1774852000000100?thread_ts=1774618000.000100&cid=C0DEMOCHAN1"
        )
        assert SlackPermalink.parse(permalink) == SlackPermalink(
            "C0DEMOCHAN1", "1774852000.000100", "1774618000.000100"
        )


@dataclass
class _FakePost:
    responses: list[httpx.Response]
    calls: list[dict[str, object]] = field(default_factory=list)

    def __call__(self, url: str, **kwargs: object) -> httpx.Response:
        self.calls.append({"url": url, **kwargs})
        return self.responses.pop(0)


def _empty_message(*_a: object, **_kw: object) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "message": {}}, request=httpx.Request("GET", "x"))


@pytest.mark.usefixtures("db")
class TestAddReaction:
    @pytest.fixture(autouse=True)
    def _message_carries_no_reaction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(slack_reactions.httpx, "get", _empty_message)

    def test_returns_false_when_any_arg_missing(self) -> None:
        assert add_reaction("", "C1", "1.0", "tada") is False
        assert add_reaction("t", "", "1.0", "tada") is False
        assert add_reaction("t", "C1", "", "tada") is False
        assert add_reaction("t", "C1", "1.0", "") is False

    def test_posts_and_returns_true_on_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        post = _FakePost(responses=[httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", "x"))])
        monkeypatch.setattr(slack_reactions.httpx, "post", post)

        assert add_reaction("xoxb", "C1", "1700.000100", "tada") is True
        assert post.calls[0]["url"] == "https://slack.com/api/reactions.add"
        assert post.calls[0]["data"] == {"channel": "C1", "timestamp": "1700.000100", "name": "tada"}

    def test_already_reacted_counts_as_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        post = _FakePost(
            responses=[
                httpx.Response(200, json={"ok": False, "error": "already_reacted"}, request=httpx.Request("POST", "x")),
            ],
        )
        monkeypatch.setattr(slack_reactions.httpx, "post", post)
        assert add_reaction("xoxb", "C1", "1.0", "tada") is True

    def test_other_error_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Any Slack ``ok:false`` raises :class:`SlackReactionError`.

        Before, the helper returned ``False`` on every non-``already_reacted``
        error — that let callers silently substitute a
        ``chat.postMessage(text=":emoji:")`` thread reply, which the BINDING
        rule against bare emoji thread replies forbids. Raising
        loudly at the helper boundary forecloses the silent swallow.
        """
        from teatree.backends.slack.react_errors import SlackReactionError

        post = _FakePost(
            responses=[
                httpx.Response(
                    200,
                    json={"ok": False, "error": "channel_not_found"},
                    request=httpx.Request("POST", "x"),
                ),
            ],
        )
        monkeypatch.setattr(slack_reactions.httpx, "post", post)
        with pytest.raises(SlackReactionError) as exc_info:
            add_reaction("xoxb", "C1", "1.0", "tada")
        assert exc_info.value.error_code == "channel_not_found"

    def test_http_error_swallowed_and_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_a: object, **_kw: object) -> httpx.Response:
            msg = "boom"
            raise httpx.ConnectError(msg)

        monkeypatch.setattr(slack_reactions.httpx, "post", _raise)
        assert add_reaction("xoxb", "C1", "1.0", "tada") is False

    def test_non_2xx_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        post = _FakePost(responses=[httpx.Response(500, request=httpx.Request("POST", "x"))])
        monkeypatch.setattr(slack_reactions.httpx, "post", post)
        assert add_reaction("xoxb", "C1", "1.0", "tada") is False

    def test_non_json_2xx_body_degrades_to_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A 2xx body that is not JSON degrades to ``False`` rather than crashing.

        Slack (or an intercepting proxy) can return a 2xx whose body is HTML or
        empty. ``response.json()`` then raises ``json.JSONDecodeError``; an
        uncaught raise crashes the reaction path instead of degrading it. The
        unparsable 2xx must take the same failure contract as a transport
        error: logged + ``return False``, never propagated.
        """
        post = _FakePost(
            responses=[httpx.Response(200, content=b"<html>not json</html>", request=httpx.Request("POST", "x"))],
        )
        monkeypatch.setattr(slack_reactions.httpx, "post", post)
        assert add_reaction("xoxb", "C1", "1.0", "tada") is False


class TestAddReactionVerified:
    """``add_reaction_verified`` wraps ``add_reaction`` with a verify-by-reread."""

    def test_write_failure_skips_reread_and_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(slack_reactions, "add_reaction", lambda *_a, **_kw: False)

        def _unexpected_get(*_a: object, **_kw: object) -> httpx.Response:
            msg = "reread must not run when the write itself failed"
            raise AssertionError(msg)

        monkeypatch.setattr(slack_reactions.httpx, "get", _unexpected_get)
        assert add_reaction_verified("xoxb", "C1", "1.0", "tada", reactor_id="U1") is False

    def test_confirmed_when_reread_observes_the_emoji(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(slack_reactions, "add_reaction", lambda *_a, **_kw: True)
        response = httpx.Response(
            200,
            json={"ok": True, "message": {"reactions": [{"name": "tada", "count": 1, "users": ["U1"]}]}},
            request=httpx.Request("GET", "x"),
        )
        monkeypatch.setattr(slack_reactions.httpx, "get", lambda *_a, **_kw: response)
        assert add_reaction_verified("xoxb", "C1", "1.0", "tada", reactor_id="U1") is True

    def test_not_confirmed_when_reread_does_not_observe_the_emoji(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(slack_reactions, "add_reaction", lambda *_a, **_kw: True)
        response = httpx.Response(
            200,
            json={"ok": True, "message": {"reactions": []}},
            request=httpx.Request("GET", "x"),
        )
        monkeypatch.setattr(slack_reactions.httpx, "get", lambda *_a, **_kw: response)
        assert add_reaction_verified("xoxb", "C1", "1.0", "tada", reactor_id="U1") is False

    def test_not_confirmed_when_reread_transport_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(slack_reactions, "add_reaction", lambda *_a, **_kw: True)

        def _raise(*_a: object, **_kw: object) -> httpx.Response:
            msg = "boom"
            raise httpx.ConnectError(msg)

        monkeypatch.setattr(slack_reactions.httpx, "get", _raise)
        assert add_reaction_verified("xoxb", "C1", "1.0", "tada", reactor_id="U1") is False

    def test_not_confirmed_when_reread_reports_slack_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(slack_reactions, "add_reaction", lambda *_a, **_kw: True)
        response = httpx.Response(
            200,
            json={"ok": False, "error": "channel_not_found"},
            request=httpx.Request("GET", "x"),
        )
        monkeypatch.setattr(slack_reactions.httpx, "get", lambda *_a, **_kw: response)
        assert add_reaction_verified("xoxb", "C1", "1.0", "tada", reactor_id="U1") is False

    def test_not_confirmed_when_reread_body_is_not_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A non-JSON 2xx reread body degrades to not-confirmed rather than crashing."""
        monkeypatch.setattr(slack_reactions, "add_reaction", lambda *_a, **_kw: True)
        response = httpx.Response(200, content=b"<html>not json</html>", request=httpx.Request("GET", "x"))
        monkeypatch.setattr(slack_reactions.httpx, "get", lambda *_a, **_kw: response)
        assert add_reaction_verified("xoxb", "C1", "1.0", "tada", reactor_id="U1") is False

    def test_passes_channel_and_timestamp_to_reactions_get(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(slack_reactions, "add_reaction", lambda *_a, **_kw: True)
        calls: list[dict[str, object]] = []

        def _get(url: str, **kwargs: object) -> httpx.Response:
            calls.append({"url": url, **kwargs})
            return httpx.Response(
                200,
                json={"ok": True, "message": {"reactions": [{"name": "tada", "count": 1, "users": ["U1"]}]}},
                request=httpx.Request("GET", "x"),
            )

        monkeypatch.setattr(slack_reactions.httpx, "get", _get)
        add_reaction_verified("xoxb", "C1", "1700.000100", "tada", reactor_id="U1")
        assert calls[0]["url"] == "https://slack.com/api/reactions.get"
        assert calls[0]["params"] == {"channel": "C1", "timestamp": "1700.000100", "full": "true"}


class TestRereadIsKeyedOnTheReactor:
    """The confirmation counts only the identity that reacted, never a colleague holding the same emoji."""

    @staticmethod
    def _reread_returns(monkeypatch: pytest.MonkeyPatch, users: list[str]) -> None:
        monkeypatch.setattr(slack_reactions, "add_reaction", lambda *_a, **_kw: True)
        response = httpx.Response(
            200,
            json={"ok": True, "message": {"reactions": [{"name": "tada", "count": len(users), "users": users}]}},
            request=httpx.Request("GET", "x"),
        )
        monkeypatch.setattr(slack_reactions.httpx, "get", lambda *_a, **_kw: response)

    def test_a_colleagues_emoji_does_not_confirm_the_factorys_reaction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._reread_returns(monkeypatch, ["U0COLLEAGUE"])
        assert add_reaction_verified("xoxb", "C1", "1.0", "tada", reactor_id="U0FACTORYBOT") is False

    def test_the_reactors_own_emoji_confirms_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._reread_returns(monkeypatch, ["U0COLLEAGUE", "U0FACTORYBOT"])
        assert add_reaction_verified("xoxb", "C1", "1.0", "tada", reactor_id="U0FACTORYBOT") is True

    def test_an_unknown_reactor_never_confirms(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._reread_returns(monkeypatch, ["U0COLLEAGUE"])
        assert add_reaction_verified("xoxb", "C1", "1.0", "tada", reactor_id="") is False


class TestIterPrPermalinks:
    def test_collects_only_non_empty_string_permalinks(self) -> None:
        ticket = SimpleNamespace(
            extra={
                "prs": {
                    "a": {"review_permalink": "https://team.slack.com/archives/C1/p1700000000000100"},
                    "b": {"review_permalink": ""},
                    "c": {},
                    "d": {"review_permalink": 42},
                    "e": "not-a-dict",
                },
            },
        )
        assert _iter_pr_permalinks(ticket) == ["https://team.slack.com/archives/C1/p1700000000000100"]

    def test_empty_when_no_prs(self) -> None:
        assert _iter_pr_permalinks(SimpleNamespace(extra={})) == []
        assert _iter_pr_permalinks(SimpleNamespace(extra={"prs": "garbage"})) == []
        assert _iter_pr_permalinks(SimpleNamespace(extra=None)) == []


@dataclass
class _StubConfig:
    token: str
    emojis: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_TRANSITION_EMOJIS))

    def get_slack_token(self) -> str:
        return self.token

    def get_transition_emojis(self) -> dict[str, str]:
        return self.emojis


@dataclass
class _StubOverlay:
    config: _StubConfig


class TestAddReactionsForTransition:
    @pytest.fixture(autouse=True)
    def _present(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.on_behalf_gate_recorded.owner_voice_permitted", lambda: True)

    def _ticket(
        self,
        permalinks: list[str],
        overlay: str = "",
        role: str = "author",
    ) -> SimpleNamespace:
        return SimpleNamespace(
            extra={"prs": {f"pr-{i}": {"review_permalink": p} for i, p in enumerate(permalinks)}},
            overlay=overlay,
            role=role,
        )

    @pytest.mark.usefixtures("db")
    def test_a_permanently_refused_transition_is_recorded_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        channel, ts = "C9", "1700000000.000100"
        ticket = self._ticket(["https://team.slack.com/archives/C9/p1700000000000100"])
        config = _StubConfig(token="xoxp-test", emojis={"mark_merged": "tada"})
        monkeypatch.setattr(slack_reactions, "get_overlay", lambda **_kw: _StubOverlay(config=config))
        monkeypatch.setattr(slack_reactions.httpx, "get", _empty_message)
        refusal = httpx.Response(200, json={"ok": False, "error": "missing_scope"})
        post = _FakePost(responses=[refusal, refusal])
        monkeypatch.setattr(slack_reactions.httpx, "post", post)

        for _tick in range(2):
            assert add_reactions_for_transition(ticket, "mark_merged") == 0

        assert len(post.calls) == 1
        claim = OutboundClaim.objects.get(idempotency_key=OutboundClaim.reaction_key(channel, ts, "tada"))
        assert claim.drift_detected
        assert "missing_scope" in claim.drift_reason

    def test_target_peek_uses_the_same_permalink_parser_as_publish(self) -> None:
        publisher = slack_reactions.SlackReactionPublisher()
        assert not publisher.has_transition_target(self._ticket([]))
        assert not publisher.has_transition_target(self._ticket(["https://example.invalid/message"]))
        assert publisher.has_transition_target(
            self._ticket(["https://example.invalid/message", "https://team.slack.com/archives/C9/p1700000000000100"])
        )
        assert not publisher.has_transition_target(SimpleNamespace(extra={"prs": ["unexpected"]}))

    def test_posts_one_reaction_per_permalink(self, monkeypatch: pytest.MonkeyPatch) -> None:
        overlay = _StubOverlay(_StubConfig(token="xoxb"))
        monkeypatch.setattr(
            "teatree.backends.slack.reactions.get_overlay",
            lambda name=None: overlay,
        )
        calls: list[tuple[str, str, str, str]] = []

        def _fake_add(token: str, channel: str, ts: str, emoji: str, **_kw: object) -> bool:
            calls.append((token, channel, ts, emoji))
            return True

        monkeypatch.setattr(slack_reactions, "add_reaction_verified", _fake_add)

        ticket = self._ticket(
            [
                "https://team.slack.com/archives/C111/p1700000001000100",
                "https://team.slack.com/archives/C222/p1700000002000200",
            ],
        )
        assert add_reactions_for_transition(ticket, "mark_merged") == 2
        assert calls == [
            ("xoxb", "C111", "1700000001.000100", "tada"),
            ("xoxb", "C222", "1700000002.000200", "tada"),
        ]

    def test_skips_unparseable_permalinks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        overlay = _StubOverlay(_StubConfig(token="xoxb"))
        monkeypatch.setattr("teatree.backends.slack.reactions.get_overlay", lambda name=None: overlay)
        monkeypatch.setattr(slack_reactions, "add_reaction_verified", lambda *a, **kw: True)

        ticket = self._ticket(["not-a-permalink", "https://team.slack.com/archives/C1/p1700000000000100"])
        assert add_reactions_for_transition(ticket, "mark_merged") == 1

    def test_no_op_when_transition_unmapped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        overlay = _StubOverlay(_StubConfig(token="xoxb"))
        monkeypatch.setattr("teatree.backends.slack.reactions.get_overlay", lambda name=None: overlay)
        called = []
        monkeypatch.setattr(slack_reactions, "add_reaction_verified", lambda *a, **kw: called.append(a) or True)

        ticket = self._ticket(["https://team.slack.com/archives/C1/p1700000000000100"])
        assert add_reactions_for_transition(ticket, "unmapped_transition") == 0
        assert called == []

    def test_no_op_when_no_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        overlay = _StubOverlay(_StubConfig(token=""))
        monkeypatch.setattr("teatree.backends.slack.reactions.get_overlay", lambda name=None: overlay)
        called = []
        monkeypatch.setattr(slack_reactions, "add_reaction_verified", lambda *a, **kw: called.append(a) or True)

        ticket = self._ticket(["https://team.slack.com/archives/C1/p1700000000000100"])
        assert add_reactions_for_transition(ticket, "mark_merged") == 0
        assert called == []

    def test_counts_only_successful_reactions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        overlay = _StubOverlay(_StubConfig(token="xoxb"))
        monkeypatch.setattr("teatree.backends.slack.reactions.get_overlay", lambda name=None: overlay)
        results = iter([True, False, True])
        monkeypatch.setattr(slack_reactions, "add_reaction_verified", lambda *a, **kw: next(results))

        ticket = self._ticket(
            [
                "https://team.slack.com/archives/C1/p1700000001000100",
                "https://team.slack.com/archives/C2/p1700000002000100",
                "https://team.slack.com/archives/C3/p1700000003000100",
            ],
        )
        assert add_reactions_for_transition(ticket, "mark_merged") == 2

    def test_skips_eyes_on_authored_ticket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Author's own request_review must NOT put :eyes: on the author's PR broadcast.

        The transition ``request_review`` maps to ``eyes`` in the default emoji map,
        signalling "someone is engaging with this PR". When the loop user — the
        ticket's author — transitions their OWN ticket into the reviewing phase,
        posting :eyes: on the author's review-channel broadcast looks like the author
        is reviewing their own MR, which inverts the intended signal. Skip these
        reactions when ``ticket.role == "author"`` and the transition emoji is
        :eyes:.
        """
        overlay = _StubOverlay(_StubConfig(token="xoxb"))
        monkeypatch.setattr("teatree.backends.slack.reactions.get_overlay", lambda name=None: overlay)
        calls: list[tuple[str, str, str, str]] = []
        monkeypatch.setattr(
            slack_reactions,
            "add_reaction_verified",
            lambda token, ch, ts, emoji, **_kw: calls.append((token, ch, ts, emoji)) or True,
        )

        ticket = self._ticket(
            [
                "https://team.slack.com/archives/C111/p1700000001000100",
                "https://team.slack.com/archives/C222/p1700000002000200",
            ],
            role="author",
        )
        assert add_reactions_for_transition(ticket, "request_review") == 0
        assert calls == []

    def test_posts_eyes_on_reviewer_ticket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Reviewer role still triggers :eyes: — the author skip does not affect reviewer flows."""
        overlay = _StubOverlay(_StubConfig(token="xoxb"))
        monkeypatch.setattr("teatree.backends.slack.reactions.get_overlay", lambda name=None: overlay)
        calls: list[tuple[str, str, str, str]] = []
        monkeypatch.setattr(
            slack_reactions,
            "add_reaction_verified",
            lambda token, ch, ts, emoji, **_kw: calls.append((token, ch, ts, emoji)) or True,
        )

        ticket = self._ticket(
            ["https://team.slack.com/archives/C111/p1700000001000100"],
            role="reviewer",
        )
        assert add_reactions_for_transition(ticket, "request_review") == 1
        assert calls == [("xoxb", "C111", "1700000001.000100", "eyes")]

    def test_posts_outcome_emoji_on_authored_ticket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Outcome emojis (tada) still post on authored tickets — only :eyes: is gated."""
        overlay = _StubOverlay(_StubConfig(token="xoxb"))
        monkeypatch.setattr("teatree.backends.slack.reactions.get_overlay", lambda name=None: overlay)
        calls: list[tuple[str, str, str, str]] = []
        monkeypatch.setattr(
            slack_reactions,
            "add_reaction_verified",
            lambda token, ch, ts, emoji, **_kw: calls.append((token, ch, ts, emoji)) or True,
        )

        ticket = self._ticket(
            ["https://team.slack.com/archives/C111/p1700000001000100"],
            role="author",
        )
        assert add_reactions_for_transition(ticket, "mark_merged") == 1
        assert calls == [("xoxb", "C111", "1700000001.000100", "tada")]

    def test_overlay_override_takes_precedence(self, monkeypatch: pytest.MonkeyPatch) -> None:
        overlay = _StubOverlay(_StubConfig(token="xoxb", emojis={"mark_merged": "rocket"}))
        monkeypatch.setattr("teatree.backends.slack.reactions.get_overlay", lambda name=None: overlay)
        recorded: list[str] = []
        monkeypatch.setattr(
            slack_reactions, "add_reaction_verified", lambda _t, _c, _ts, emoji, **_kw: recorded.append(emoji) or True
        )

        ticket = self._ticket(["https://team.slack.com/archives/C1/p1700000000000100"])
        add_reactions_for_transition(ticket, "mark_merged")
        assert recorded == ["rocket"]

    def test_an_overlay_mapping_a_transition_to_the_approval_check_posts_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        overlay = _StubOverlay(_StubConfig(token="xoxb", emojis={"approve": "white_check_mark"}))
        monkeypatch.setattr("teatree.backends.slack.reactions.get_overlay", lambda name=None: overlay)
        monkeypatch.setattr(slack_reactions, "add_reaction_verified", lambda *_a, **_kw: pytest.fail("posted"))

        ticket = self._ticket(["https://team.slack.com/archives/C1/p1700000000000100"])
        assert add_reactions_for_transition(ticket, "approve") == 0


class TestOverlayConfigTransitionEmojis:
    """OverlayConfig.get_transition_emojis merges override onto defaults."""

    def test_returns_defaults_when_unset(self) -> None:
        from teatree.core.overlay import OverlayConfig

        config = OverlayConfig()
        emojis = config.get_transition_emojis()
        assert emojis == DEFAULT_TRANSITION_EMOJIS
        # returned dict is a copy — mutating it must not affect future calls
        emojis["mark_merged"] = "poop"
        assert config.get_transition_emojis()["mark_merged"] == DEFAULT_TRANSITION_EMOJIS["mark_merged"]

    def test_override_merges_on_top_of_defaults(self) -> None:
        from teatree.core.overlay import OverlayConfig

        config = OverlayConfig()
        config.transition_emojis = {"mark_merged": "rocket", "ship": "ship"}
        merged = config.get_transition_emojis()
        assert merged["mark_merged"] == "rocket"
        assert merged["ship"] == "ship"
        # Default keys still present
        assert merged["rework"] == DEFAULT_TRANSITION_EMOJIS["rework"]


class TestTransitionReactionsOutsidePresent:
    """Outside a ``*`` preset the ticket-state reaction goes out with the bot token too."""

    def test_the_bot_token_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.on_behalf_gate_recorded.owner_voice_permitted", lambda: False)
        monkeypatch.setattr(
            "teatree.core.backend_factory.messaging_from_overlay",
            lambda *_a, **_kw: SimpleNamespace(routed_token=lambda _channel, *, as_bot: "xoxb-bot" if as_bot else ""),
        )
        monkeypatch.setattr(
            slack_reactions,
            "get_overlay",
            lambda **_kw: _StubOverlay(config=_StubConfig(token="xoxp-owner", emojis={"mark_merged": "tada"})),
        )
        monkeypatch.setattr(slack_reactions, "_transition_targets", lambda _ticket: [("C9", "1700000000.000100")])
        recorded: list[str] = []
        monkeypatch.setattr(
            slack_reactions, "add_reaction_verified", lambda token, *_a, **_kw: recorded.append(token) or True
        )

        posted = add_reactions_for_transition(SimpleNamespace(overlay="", role="author"), "mark_merged")

        assert posted == 1
        assert recorded == ["xoxb-bot"]


class TestTheTransitionTokenOutsidePresent:
    """Outside a ``*`` preset the bot token goes out only past the destination check."""

    @pytest.fixture(autouse=True)
    def _away(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.on_behalf_gate_recorded.owner_voice_permitted", lambda: False)
        monkeypatch.setattr(
            slack_reactions,
            "get_overlay",
            lambda **_kw: _StubOverlay(config=_StubConfig(token="xoxp-owner", emojis={"mark_merged": "tada"})),
        )
        monkeypatch.setattr(slack_reactions, "_transition_targets", lambda _ticket: [("C9", "1700000000.000100")])
        monkeypatch.setattr(slack_reactions, "add_reaction_verified", lambda *_a, **_kw: pytest.fail("posted"))

    @staticmethod
    def _merged() -> int:
        return add_reactions_for_transition(SimpleNamespace(overlay="", role="author"), "mark_merged")

    def test_a_refused_destination_posts_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(channel: str, *, as_bot: bool) -> str:
            raise OwnerDmOnlyError(channel)

        monkeypatch.setattr(
            "teatree.core.backend_factory.messaging_from_overlay",
            lambda *_a, **_kw: SimpleNamespace(routed_token=refuse),
        )

        assert self._merged() == 0

    def test_a_backend_without_a_bot_route_posts_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.backend_factory.messaging_from_overlay", lambda *_a, **_kw: object())

        assert self._merged() == 0
