"""The one ladder, exercised for each repository class: every action ends in a credential or in one recorded request.

A held cell is the ladder's last rung: the request reaches the grant route with the remedy that would let it resolve.
The one cell that resolves to a person without a stored login is a merge request outside the product repositories: the
writer opens it under that person's own token for the projects its secret lists, and the ladder serves no credential.
A credential nobody stored cannot be served.
A reader that needs a token of its own gets the READ cell of its class: the same secret, the same request.
"""

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from teatree.deployment_mode import MODE_SETTING
from teatree.forge_identity import Action, Identity, Kind, Refusal, read_token, resolve
from teatree.forge_identity.entries import PAT_ENTRY, user_entry
from teatree.forge_writer.venue import SOCKET_SETTING
from teatree.ops.models import CapabilityFact, ForgeWrite
from tests._forge_identity_kit import CANARY, FACTORY, RULED, IdentityCase

READS = {Action.READ, Action.HOOK_CLONE}
PERSON_ACTIONS = {Action.APPROVE, Action.MERGE}
BOT, USER = Kind.BOT_ACCOUNT, Kind.USER_FALLBACK


@dataclass(frozen=True, slots=True)
class Answer:
    """What a cell of the table resolves to: a kind at a rung and whether a grant row is written, or a held request."""

    kind: Kind | None
    rung: int = 0
    grant_recorded: bool = False
    remedy: str = ""
    via: str = "direct"


HELD_FOR_A_PUSH = Answer(None, remedy="held: the ship push of the branch opens its merge request in the admin's name")
NO_USER_ENTRY_ON_FILE = Answer(None, remedy=f"store {user_entry('operator')}")
NO_VISIBLE_PROJECT_TO_READ = Answer(None, remedy="give factory-bot Reporter")
BY_THE_BOT = Answer(BOT, 1)
HELD_REMEDIES = {
    Action.READ: NO_VISIBLE_PROJECT_TO_READ,
    Action.HOOK_CLONE: NO_USER_ENTRY_ON_FILE,
    Action.GIT_PUSH: NO_USER_ENTRY_ON_FILE,
    Action.PIPELINE: NO_USER_ENTRY_ON_FILE,
    Action.MR_WRITE: HELD_FOR_A_PUSH,
    Action.E2E_LOGIN: NO_USER_ENTRY_ON_FILE,
}
BY_THE_BOT_AS_A_GRANT = Answer(BOT, 1, grant_recorded=True)
BY_THE_USER_ON_FILE = Answer(USER, 4)
BY_THE_USER_AS_A_GRANT = Answer(USER, 4, grant_recorded=True)
BY_THE_WRITERS_PERSON_LANE = Answer(USER, 4, via="writer")
UNRULED = "example/skills"


@dataclass(frozen=True, slots=True, kw_only=True)
class RepositoryClass:
    name: str
    repo: str
    bot_level: int | None = None
    exception_on_file: bool = False
    user_entry_stored: bool = True
    expected: dict[Action, Answer]

    def secret_of(self, kind: Kind) -> str:
        return {BOT: "bot-token", USER: CANARY}[kind]


CLASSES = (
    RepositoryClass(
        name="factory repository",
        repo=FACTORY,
        bot_level=30,
        expected={
            Action.READ: BY_THE_BOT_AS_A_GRANT,
            Action.HOOK_CLONE: BY_THE_BOT,
            Action.GIT_PUSH: BY_THE_BOT,
            Action.PIPELINE: BY_THE_BOT,
            Action.E2E_LOGIN: BY_THE_BOT,
            Action.MR_WRITE: BY_THE_BOT,
        },
    ),
    RepositoryClass(
        name="product with a developer bot",
        repo=RULED,
        bot_level=30,
        expected={
            Action.READ: BY_THE_BOT_AS_A_GRANT,
            Action.HOOK_CLONE: BY_THE_BOT,
            Action.GIT_PUSH: BY_THE_BOT,
            Action.PIPELINE: BY_THE_BOT,
            Action.E2E_LOGIN: BY_THE_BOT,
            Action.MR_WRITE: BY_THE_BOT,
        },
    ),
    RepositoryClass(
        name="product with a reporter bot and no exception",
        repo=RULED,
        bot_level=20,
        expected={
            Action.READ: BY_THE_BOT_AS_A_GRANT,
            Action.HOOK_CLONE: BY_THE_BOT,
            Action.GIT_PUSH: BY_THE_USER_AS_A_GRANT,
            Action.PIPELINE: BY_THE_USER_AS_A_GRANT,
            Action.E2E_LOGIN: BY_THE_USER_AS_A_GRANT,
            Action.MR_WRITE: HELD_FOR_A_PUSH,
        },
    ),
    RepositoryClass(
        name="unruled project with a reporter bot",
        repo=UNRULED,
        bot_level=20,
        expected={
            Action.READ: BY_THE_BOT_AS_A_GRANT,
            Action.HOOK_CLONE: BY_THE_BOT,
            Action.GIT_PUSH: BY_THE_USER_AS_A_GRANT,
            Action.PIPELINE: BY_THE_USER_AS_A_GRANT,
            Action.E2E_LOGIN: BY_THE_USER_AS_A_GRANT,
            Action.MR_WRITE: BY_THE_WRITERS_PERSON_LANE,
        },
    ),
    RepositoryClass(
        name="unruled project the bot cannot see, and no user entry stored",
        repo=UNRULED,
        user_entry_stored=False,
        expected={
            **{action: HELD_REMEDIES[action] for action in Action if action not in PERSON_ACTIONS},
            Action.MR_WRITE: BY_THE_WRITERS_PERSON_LANE,
        },
    ),
    RepositoryClass(
        name="product the bot cannot see, with an exception",
        repo=RULED,
        exception_on_file=True,
        expected={
            Action.READ: BY_THE_USER_AS_A_GRANT,
            Action.HOOK_CLONE: BY_THE_USER_ON_FILE,
            Action.GIT_PUSH: BY_THE_USER_ON_FILE,
            Action.PIPELINE: BY_THE_USER_AS_A_GRANT,
            Action.E2E_LOGIN: BY_THE_USER_AS_A_GRANT,
            Action.MR_WRITE: HELD_FOR_A_PUSH,
        },
    ),
    RepositoryClass(
        name="product the bot cannot see, with no exception",
        repo=RULED,
        expected={
            Action.READ: BY_THE_USER_AS_A_GRANT,
            Action.HOOK_CLONE: BY_THE_USER_AS_A_GRANT,
            Action.GIT_PUSH: BY_THE_USER_AS_A_GRANT,
            Action.PIPELINE: BY_THE_USER_AS_A_GRANT,
            Action.E2E_LOGIN: BY_THE_USER_AS_A_GRANT,
            Action.MR_WRITE: HELD_FOR_A_PUSH,
        },
    ),
    RepositoryClass(
        name="product the bot cannot see, and no user entry stored",
        repo=RULED,
        user_entry_stored=False,
        # Approve and merge never take this ladder: a person action on a product repository is refused outright.
        expected={action: HELD_REMEDIES[action] for action in Action if action not in PERSON_ACTIONS},
    ),
)


def forge(*, bot_level: int | None, user_scopes: list[str]) -> Callable[..., httpx.Response]:
    def answer(url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        is_bot = headers["PRIVATE-TOKEN"] == "bot-token"
        if "personal_access_tokens/self" in url:
            body = {"scopes": user_scopes, "user_id": 71, "expires_at": "2099-01-01", "revoked": False}
        elif url.endswith("/user"):
            body = {"id": 71, "username": "factory-bot" if is_bot else "operator"}
        elif is_bot and bot_level is None:
            return httpx.Response(404, json={}, request=request)
        else:
            body = {"id": 71, "access_level": 30 if not is_bot else bot_level}
        return httpx.Response(200, json=body, request=request)

    return answer


class TestTheIdentityLadderPerRepositoryClass(IdentityCase):
    @contextmanager
    def _venue(self, repository: RepositoryClass, action: Action) -> Iterator[None]:
        CapabilityFact.objects.all().delete()
        ForgeWrite.objects.all().delete()
        self.grant(repo=RULED if repository.exception_on_file else "example/elsewhere")
        scopes = ["read_repository"] if action in READS else ["write_repository"]
        stored = CANARY if repository.user_entry_stored else ""
        with (
            patch(
                "teatree.forge_client.pool.api.get",
                side_effect=forge(bot_level=repository.bot_level, user_scopes=scopes),
            ),
            patch("teatree.utils.secrets.read_pass", return_value=stored),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            yield

    def _resolve(self, repository: RepositoryClass, action: Action) -> Identity:
        with self._venue(repository, action):
            return resolve(repository.repo, action)

    def _assert_ledger(self, answer: Answer) -> None:
        assert ForgeWrite.objects.filter(kind="capability_missing").count() == int(answer.kind is None)
        assert ForgeWrite.objects.filter(kind="capability_grant").exists() is answer.grant_recorded

    def _check(self, repository: RepositoryClass, action: Action, answer: Answer) -> None:
        if answer.kind is None:
            with pytest.raises(Refusal) as held:
                self._resolve(repository, action)
            assert answer.remedy in str(held.value)
            self._assert_ledger(answer)
            return
        identity = self._resolve(repository, action)
        assert (identity.kind, identity.rung, identity.via) == (answer.kind, answer.rung, answer.via)
        self._assert_ledger(answer)
        assert CANARY not in repr(identity)

    def _check_reader(self, repository: RepositoryClass, answer: Answer) -> None:
        with self._venue(repository, Action.READ):
            if answer.kind is None:
                with pytest.raises(Refusal) as held:
                    read_token(repository.repo)
                assert answer.remedy in str(held.value)
            else:
                assert read_token(repository.repo) == repository.secret_of(answer.kind)
        self._assert_ledger(answer)

    def test_every_action_of_every_repository_class_resolves_to_its_rung_or_one_request_naming_its_remedy(self) -> None:
        for repository in CLASSES:
            assert set(repository.expected) == set(Action) - PERSON_ACTIONS, repository.name
            for action, answer in repository.expected.items():
                with self.subTest(repository=repository.name, action=action):
                    self._check(repository, action, answer)
                    if action is Action.READ:
                        self._check_reader(repository, answer)

    def test_a_personal_instance_takes_every_bot_rung_a_company_one_takes(self) -> None:
        bot_rungs = [
            (repository, action)
            for repository in CLASSES
            for action, answer in repository.expected.items()
            if answer.kind is Kind.BOT_ACCOUNT
        ]
        for repository, action in bot_rungs:
            with (
                self.subTest(repository=repository.name, action=action),
                patch.dict(os.environ, {MODE_SETTING: "personal"}),
            ):
                try:
                    kind = self._resolve(repository, action).kind
                except Refusal:
                    kind = None
                assert kind is Kind.BOT_ACCOUNT
        assert bot_rungs

    def test_with_no_writer_a_personal_instance_opens_its_merge_request_itself_but_still_holds_a_products(self) -> None:
        classes = {repository.name: repository for repository in CLASSES}
        with patch.dict(os.environ, {MODE_SETTING: "personal", SOCKET_SETTING: ""}):
            self._check(classes["unruled project with a reporter bot"], Action.MR_WRITE, BY_THE_USER_AS_A_GRANT)
            self._check(classes["product with a reporter bot and no exception"], Action.MR_WRITE, HELD_FOR_A_PUSH)

    def test_a_personal_instance_that_has_a_writer_keeps_the_writers_person_lane(self) -> None:
        unruled = next(repository for repository in CLASSES if repository.name == "unruled project with a reporter bot")
        with patch.dict(os.environ, {MODE_SETTING: "personal", SOCKET_SETTING: "/tmp/fixture-writer"}):
            self._check(unruled, Action.MR_WRITE, BY_THE_WRITERS_PERSON_LANE)


TRACKER = "example-group/tracker"
TRACKER_ISSUE = f"https://gitlab.com/{TRACKER}/-/issues/8"
PAT = "owner-pat-canary-3d7e"
WRITE_CANARY = "product-write-token-canary-9b4d"


class TestATrackerReadAsksTheOneLadder(IdentityCase):
    """A reader that needs a token of its own takes what the ladder grants, never the stored owner PAT."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("teatree.forge_writes.log_line.post_text", return_value=True))
        writer_secret = SimpleNamespace(returncode=0, stdout=WRITE_CANARY)
        self.enterContext(patch("teatree.forge_writer.secret_fetch.run_bounded_group", return_value=writer_secret))

    def _store(self, entries: dict[str, str], *, bot_level: int | None) -> None:
        self.enterContext(
            patch(
                "teatree.forge_client.pool.api.get",
                side_effect=forge(bot_level=bot_level, user_scopes=["read_repository"]),
            )
        )
        self.enterContext(patch("teatree.utils.secrets.read_pass", side_effect=lambda name: entries.get(name, "")))

    def test_a_tracker_the_bot_cannot_see_is_read_with_the_users_token_and_the_grant_is_recorded(self) -> None:
        self._store({PAT_ENTRY: PAT, user_entry("operator"): CANARY}, bot_level=None)

        assert read_token(TRACKER) == CANARY

        grant = ForgeWrite.objects.get(kind="capability_grant", project_path=TRACKER)
        assert (grant.identity_kind, grant.rung) == ("user_fallback", 4)

    def test_a_tracker_the_bot_can_read_is_read_with_the_bot_and_one_call_records_one_grant(self) -> None:
        self._store({PAT_ENTRY: PAT}, bot_level=20)

        assert read_token(TRACKER) == "bot-token"

        grant = ForgeWrite.objects.get(kind="capability_grant", project_path=TRACKER)
        assert (grant.identity_kind, grant.rung) == ("bot_account", 1)

    def test_a_tracker_nothing_on_file_can_read_is_one_recorded_request_not_the_stored_pat(self) -> None:
        self._store({PAT_ENTRY: PAT}, bot_level=None)

        with pytest.raises(Refusal):
            read_token(TRACKER)

        assert ForgeWrite.objects.filter(kind="capability_missing", project_path=TRACKER).count() == 1
