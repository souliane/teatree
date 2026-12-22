"""Who holds an emoji on a Slack message, read from its ``reactions`` block."""

from teatree.slack_reactors import reacted_by, reactors


class TestReactors:
    def test_a_missing_or_malformed_reactions_block_holds_nobody(self) -> None:
        assert reactors(None, "eyes") == frozenset()
        assert reactors({}, "eyes") == frozenset()
        assert reactors({"reactions": "not-a-list"}, "eyes") == frozenset()
        assert reactors({"reactions": ["not-a-dict", 42]}, "eyes") == frozenset()

    def test_only_the_named_emojis_users_count(self) -> None:
        message = {"reactions": [{"name": "eyes", "users": ["U1", "", 7]}, {"name": "tada", "users": ["U2"]}]}

        assert reactors(message, "eyes") == frozenset({"U1"})

    def test_a_count_without_users_names_nobody(self) -> None:
        assert reactors({"reactions": [{"name": "eyes", "count": 3}]}, "eyes") == frozenset()


class TestReactedBy:
    def test_another_reactors_identical_emoji_does_not_count(self) -> None:
        message = {"reactions": [{"name": "eyes", "users": ["U0COLLEAGUE"]}]}

        assert reacted_by(message, "eyes", {"U0FACTORYBOT", "U0ADMIN"}) is False

    def test_one_own_id_holding_it_counts(self) -> None:
        message = {"reactions": [{"name": "eyes", "users": ["U0COLLEAGUE", "U0ADMIN"]}]}

        assert reacted_by(message, "eyes", {"U0FACTORYBOT", "U0ADMIN"}) is True
        assert reacted_by(message, "tada", {"U0ADMIN"}) is False

    def test_an_empty_identity_never_matches(self) -> None:
        assert reacted_by({"reactions": [{"name": "eyes", "users": ["U1"]}]}, "eyes", ("",)) is False
