from datetime import date
from urllib.parse import parse_qs, urlsplit

import pytest

from teatree.forge_identity.introspect import TokenFacts, token_class_refusal
from teatree.secret_store.user_secret_ids import USER_KINDS
from teatree.user_secrets.connect import connector_for
from teatree.user_secrets.guides import GUIDES, guide_for


@pytest.mark.parametrize("kind", USER_KINDS)
def test_every_kind_has_a_guide_with_a_real_link_and_three_steps_unless_a_button_connects_it(kind: str) -> None:
    guide = guide_for(kind)

    assert guide.kind == kind
    assert guide.title
    assert guide.summary
    assert guide.token_shape
    assert len(guide.steps) >= (1 if connector_for(kind) else 3)
    links = [step.link for step in guide.steps if step.link]
    assert links
    assert all(urlsplit(link).scheme == "https" and urlsplit(link).netloc for link in links)


def test_the_registry_holds_exactly_the_user_kinds() -> None:
    assert set(GUIDES) == set(USER_KINDS)


def test_a_kind_without_a_guide_is_refused() -> None:
    with pytest.raises(KeyError):
        guide_for("bitbucket")


def test_the_gitlab_guide_asks_for_the_scopes_the_write_ladder_accepts_and_prefills_them() -> None:
    guide = guide_for("gitlab")
    prefilled = next(step.link for step in guide.steps if step.link and "personal_access_tokens" in step.link)
    facts = TokenFacts(frozenset(guide.scopes), 7, "amy", date.max)

    assert token_class_refusal(facts, account="amy", reading=False) == ""
    assert token_class_refusal(facts, account="amy", reading=True) == ""
    assert guide.scopes == ("api", "read_api", "read_repository", "write_repository")
    assert parse_qs(urlsplit(prefilled).query)["scopes"] == [",".join(guide.scopes)]


def test_the_gitlab_guide_says_to_keep_the_name_its_form_is_filled_in_with() -> None:
    steps = guide_for("gitlab").steps
    [form] = [step.link for step in steps if "personal_access_tokens?" in (step.link or "")]
    [name] = parse_qs(urlsplit(form).query)["name"]

    assert any(step.text == f"Keep the name {name} and pick an expiry date." for step in steps)
