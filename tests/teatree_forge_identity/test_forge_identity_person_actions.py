"""Approve and merge resolve to the person rung served by the writer, never the bot; merge stays off the product repos."""

import ast
import inspect
from contextlib import AbstractContextManager
from unittest.mock import patch

import httpx
import pytest

from teatree.forge_identity import Action, Kind, Refusal, ladder, resolve
from teatree.ops.models import CapabilityFact
from teatree.ops.models.capability_fact import Verdict
from teatree.seam_default.credentials import BotCredential
from tests._forge_identity_kit import FACTORY, IdentityCase

BILLINGAPI = "example-group/tooling/billingapi"
PERSON_ACTIONS = (Action.APPROVE, Action.MERGE)
RULED = (
    "example-group/example-product",
    "example-group/example-client",
    "example-group/example-translations",
)
_REPOSITORY_SETS = frozenset(
    {
        "ruled_ci_files",
        "is_ruled_project",
        "declared_repos",
        "bot_authored_slugs",
        "is_product_repository",
        "projects_allowing",
    }
)


def _bot_fact(*, capable: bool) -> None:
    for action in (*PERSON_ACTIONS, Action.MR_WRITE):
        CapabilityFact.objects.record(
            FACTORY, action.value, "bot-fingerprint", Verdict(capable, 30, "factory-bot", "x")
        )


def _bot_unreachable() -> AbstractContextManager[object]:
    return patch("teatree.forge_client.pool.api.get", side_effect=httpx.ReadTimeout("offline"))


class TestApproveAndMergeAreThePersonRungOnTheFactoryRepositories(IdentityCase):
    def test_the_person_rung_answers_for_every_state_of_the_capability_facts(self) -> None:
        states = {
            "no fact": lambda: None,
            "a capable bot fact": lambda: _bot_fact(capable=True),
            "a denied bot fact": lambda: _bot_fact(capable=False),
        }
        for repo in (FACTORY, BILLINGAPI):
            for action in PERSON_ACTIONS:
                for state, arrange in states.items():
                    with self.subTest(repo=repo, action=action, state=state):
                        CapabilityFact.objects.all().delete()
                        arrange()

                        identity = resolve(repo, action)

                        assert (identity.kind, identity.rung, identity.via) == (Kind.USER_FALLBACK, 4, "writer")
                        assert (identity.account, identity.repo, identity.action) == ("operator", repo, action)
                        assert identity.token is None

    def test_the_bot_is_neither_measured_nor_read_when_it_is_unreachable_or_has_no_token(self) -> None:
        with (
            _bot_unreachable(),
            patch("teatree.forge_identity.ladder.bot_credential", return_value=BotCredential("")) as bot,
        ):
            assert resolve(FACTORY, Action.APPROVE).kind is Kind.USER_FALLBACK
            assert resolve(FACTORY, Action.MERGE).kind is Kind.USER_FALLBACK

        bot.assert_not_called()
        assert not CapabilityFact.objects.exists()

    def test_the_writer_is_asked_to_act_as_the_registered_owner_and_never_a_token_is_read(self) -> None:
        with patch("teatree.utils.secrets.read_pass") as read:
            assert resolve(FACTORY, Action.MERGE).written_as.account == "operator"

        read.assert_not_called()

    def test_a_missing_owner_is_a_named_refusal_not_a_promotion_to_the_bot(self) -> None:
        with (
            patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value=""),
            pytest.raises(Refusal, match="could not establish an approving identity"),
        ):
            resolve(FACTORY, Action.APPROVE)


class TestApproveAndMergeOnTheProductRepositoriesAreThePersonRung(IdentityCase):
    def test_approve_on_a_product_repository_is_the_person_rung_through_the_writer_never_the_bot(self) -> None:
        for repo in RULED:
            for capable in (True, False):
                with self.subTest(repo=repo, bot_capable=capable):
                    CapabilityFact.objects.all().delete()
                    CapabilityFact.objects.record(
                        repo, Action.APPROVE.value, "bot-fingerprint", Verdict(capable, 30, "factory-bot", "x")
                    )

                    identity = resolve(repo, Action.APPROVE)

                    assert (identity.kind, identity.rung, identity.via) == (Kind.USER_FALLBACK, 4, "writer")
                    assert (identity.account, identity.repo, identity.token) == ("operator", repo, None)

    def test_merge_on_the_product_repositories_is_the_person_rung_through_the_writer_never_the_bot(self) -> None:
        for repo in RULED:
            with self.subTest(repo=repo):
                identity = resolve(repo, Action.MERGE)

                assert (identity.kind, identity.rung, identity.via, identity.token) == (
                    Kind.USER_FALLBACK,
                    4,
                    "writer",
                    None,
                )


class TestNoRepositoryListDecidesThePersonRung(IdentityCase):
    """Whether the owner approves is the recorded consent's call and the owner pool's reach, never a list here."""

    def test_approve_on_any_factory_repository_is_the_person_rung_through_the_writer(self) -> None:
        for repo in ("example-group/mailer", "example-group/svc-stock"):
            with self.subTest(repo=repo):
                identity = resolve(repo, Action.APPROVE)

                assert (identity.kind, identity.rung, identity.via, identity.token) == (
                    Kind.USER_FALLBACK,
                    4,
                    "writer",
                    None,
                )

    def test_the_person_rung_names_no_repository_set(self) -> None:
        tree = ast.parse(inspect.getsource(ladder))
        person = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_person")
        named = {node.id for node in ast.walk(person) if isinstance(node, ast.Name)}
        literals = [node.value for node in ast.walk(person) if isinstance(node, ast.Constant)]

        assert named.isdisjoint(_REPOSITORY_SETS), named & _REPOSITORY_SETS
        assert not [text for text in literals if isinstance(text, str) and text.startswith("example-group/")]
