"""Unit tests for the bot-identity primitives.

The backend-layer single owner of "is this Slack message the bot's own?"
logic, relocated from the loop scanner so the backend can apply it at its
read chokepoint. These cover :func:`resolve_own_identity`'s defensive
coercions of a malformed ``auth.test`` body.
"""

from dataclasses import dataclass, field

from teatree.backends.slack.self_identity import (
    OwnSlackIdentity,
    identity_from_auth_test,
    is_on_behalf_posted,
    is_self_authored,
    is_thread_root,
    resolve_own_identity,
)
from teatree.types import RawAPIDict


@dataclass
class _FakeBackend:
    auth_response: RawAPIDict = field(default_factory=dict)

    def auth_test(self) -> RawAPIDict:
        return self.auth_response


class TestResolveOwnIdentity:
    def test_resolves_user_and_bot_id(self) -> None:
        backend = _FakeBackend(auth_response={"ok": True, "user_id": "U1", "bot_id": "B1"})

        identity = resolve_own_identity(backend)

        assert identity == OwnSlackIdentity(user_id="U1", bot_id="B1")

    def test_not_ok_response_returns_none(self) -> None:
        backend = _FakeBackend(auth_response={"ok": False, "error": "invalid_auth"})

        assert resolve_own_identity(backend) is None

    def test_empty_response_returns_none(self) -> None:
        assert resolve_own_identity(_FakeBackend()) is None

    def test_non_str_ids_coerced_to_empty_and_unresolvable_returns_none(self) -> None:
        # A malformed body where both ids are non-strings coerces both to ""
        # → not resolvable → None (the line 84/86/90 branches).
        backend = _FakeBackend(auth_response={"ok": True, "user_id": 123, "bot_id": None})

        assert resolve_own_identity(backend) is None

    def test_non_str_user_id_keeps_valid_bot_id(self) -> None:
        backend = _FakeBackend(auth_response={"ok": True, "user_id": 123, "bot_id": "B1"})

        identity = resolve_own_identity(backend)

        assert identity == OwnSlackIdentity(user_id="", bot_id="B1")


class TestIsSelfAuthored:
    def test_matches_on_user_id(self) -> None:
        identity = OwnSlackIdentity(user_id="U1", bot_id="B1")
        assert is_self_authored({"user": "U1"}, identity) is True

    def test_matches_on_bot_id(self) -> None:
        identity = OwnSlackIdentity(user_id="U1", bot_id="B1")
        assert is_self_authored({"bot_id": "B1"}, identity) is True

    def test_user_authored_message_is_not_self(self) -> None:
        identity = OwnSlackIdentity(user_id="U1", bot_id="B1")
        assert is_self_authored({"user": "U_OTHER"}, identity) is False

    def test_bot_id_matches_against_user_id_when_bot_id_unknown(self) -> None:
        # auth.test returned only user_id; Slack stamped it into the post's bot_id.
        identity = OwnSlackIdentity(user_id="B_BOT", bot_id="")
        assert is_self_authored({"bot_id": "B_BOT"}, identity) is True

    def test_empty_identity_never_matches(self) -> None:
        assert is_self_authored({"user": "U1", "bot_id": "B1"}, OwnSlackIdentity(user_id="", bot_id="")) is False


class TestReacted:
    _MESSAGE: RawAPIDict = {
        "reactions": [
            {"name": "white_check_mark", "users": ["U1"], "count": 1},
            {"name": "tada", "users": ["U2"], "count": 1},
        ]
    }

    def test_only_a_reaction_listing_the_bot_user_is_the_bots(self) -> None:
        identity = OwnSlackIdentity(user_id="U1", bot_id="B1")

        assert [identity.reacted(self._MESSAGE, emoji) for emoji in ("white_check_mark", "tada", "eyes")] == [
            True,
            False,
            False,
        ]

    def test_no_user_id_or_no_reactions_is_never_the_bots(self) -> None:
        assert not OwnSlackIdentity(user_id="", bot_id="B1").reacted(self._MESSAGE, "white_check_mark")
        assert not OwnSlackIdentity(user_id="U1", bot_id="B1").reacted({"reactions": "garbled"}, "white_check_mark")


class TestIsThreadRoot:
    def test_thread_root_when_thread_ts_equals_ts(self) -> None:
        assert is_thread_root({"ts": "1.0", "thread_ts": "1.0"}) is True

    def test_not_root_when_thread_ts_differs(self) -> None:
        assert is_thread_root({"ts": "2.0", "thread_ts": "1.0"}) is False

    def test_not_root_without_thread_ts(self) -> None:
        assert is_thread_root({"ts": "1.0"}) is False


class TestIsOnBehalfPosted:
    """Distinguish an on-behalf app post from a human-typed DM."""

    def test_true_when_api_app_id_present(self) -> None:
        assert is_on_behalf_posted({"user": "U1", "api_app_id": "A0DEMOAPP1"}) is True

    def test_false_when_api_app_id_absent(self) -> None:
        assert is_on_behalf_posted({"user": "U1", "text": "hi"}) is False

    def test_false_when_api_app_id_empty_string(self) -> None:
        assert is_on_behalf_posted({"user": "U1", "api_app_id": ""}) is False

    def test_false_when_api_app_id_non_string(self) -> None:
        assert is_on_behalf_posted({"user": "U1", "api_app_id": 12345}) is False


@dataclass
class _CountingBackend:
    """Backend recording how many times ``auth.test`` was actually hit."""

    auth_response: RawAPIDict = field(default_factory=dict)
    calls: int = 0

    def auth_test(self) -> RawAPIDict:
        self.calls += 1
        return self.auth_response


@dataclass(frozen=True, slots=True)
class _UnwritableBackend:
    """A backend that refuses new attributes, so the memo cannot be stored."""

    auth_response: RawAPIDict

    def auth_test(self) -> RawAPIDict:
        return self.auth_response


class TestIdentityIsProbedOncePerBackend:
    """The docstring promised "once"; every call re-probed.

    Four call sites re-resolving per cycle put ~7 ``auth.test`` a minute on the
    wire, and the probe is fail-closed — so a rate-limit there silently disabled
    the self-filter at exactly the moment traffic was highest.
    """

    def test_repeated_resolves_hit_auth_test_once(self) -> None:
        backend = _CountingBackend(auth_response={"ok": True, "user_id": "U1", "bot_id": "B1"})

        assert resolve_own_identity(backend) == OwnSlackIdentity(user_id="U1", bot_id="B1")
        assert resolve_own_identity(backend) == OwnSlackIdentity(user_id="U1", bot_id="B1")
        assert resolve_own_identity(backend) == OwnSlackIdentity(user_id="U1", bot_id="B1")
        assert backend.calls == 1

    def test_a_failed_probe_is_not_memoised_so_a_recovery_is_seen(self) -> None:
        # Caching the failure would make one bad response outlive the outage.
        backend = _CountingBackend(auth_response={"ok": False})

        assert resolve_own_identity(backend) is None
        backend.auth_response = {"ok": True, "user_id": "U1", "bot_id": ""}
        assert resolve_own_identity(backend) == OwnSlackIdentity(user_id="U1", bot_id="")
        assert backend.calls == 2

    def test_a_backend_that_refuses_the_memo_still_resolves(self) -> None:
        backend = _UnwritableBackend(auth_response={"ok": True, "user_id": "U1", "bot_id": "B1"})

        assert resolve_own_identity(backend) == OwnSlackIdentity(user_id="U1", bot_id="B1")
        assert resolve_own_identity(backend) == OwnSlackIdentity(user_id="U1", bot_id="B1")

    def test_two_backends_do_not_share_one_identity(self) -> None:
        # The memo is per instance, so a second overlay's bot resolves its own ids.
        first = _CountingBackend(auth_response={"ok": True, "user_id": "U1", "bot_id": "B1"})
        second = _CountingBackend(auth_response={"ok": True, "user_id": "U2", "bot_id": "B2"})

        assert resolve_own_identity(first) == OwnSlackIdentity(user_id="U1", bot_id="B1")
        assert resolve_own_identity(second) == OwnSlackIdentity(user_id="U2", bot_id="B2")


class TestIdentityFromAuthTest:
    """The parse, split out so a caller holding a raw Slack response reuses it."""

    def test_reads_both_ids(self) -> None:
        parsed = identity_from_auth_test({"ok": True, "user_id": "U1", "bot_id": "B1"})

        assert parsed == OwnSlackIdentity(user_id="U1", bot_id="B1")

    def test_none_body_is_unresolved(self) -> None:
        assert identity_from_auth_test(None) is None

    def test_not_ok_body_is_unresolved(self) -> None:
        assert identity_from_auth_test({"ok": False, "error": "ratelimited"}) is None

    def test_both_ids_missing_is_unresolved(self) -> None:
        assert identity_from_auth_test({"ok": True}) is None
