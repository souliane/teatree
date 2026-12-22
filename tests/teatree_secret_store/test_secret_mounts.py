import pytest

from teatree.config.control_database import MOUNTED_URL_ID
from teatree.deploy_roles import AGENT_ROLE, ROLE_SETTING, Role, agent_run_refusal
from teatree.forge_identity.entries import user_entry
from teatree.secret_store.secret_mounts import (
    MOUNTING_ROLES,
    PERSONAL_SECRETS,
    SET_UP_SECRETS,
    RoleMounts,
    personal_secrets,
    personal_secrets_holding,
    written_secret_holding,
)
from teatree.secret_store.secret_registry import REGISTRY, find
from teatree.secret_store.user_secret_ids import USER_PREFIX, user_secret_id
from teatree.utils.forge import FORGES


@pytest.mark.parametrize("role", sorted(set(Role) - MOUNTING_ROLES))
def test_a_role_outside_the_mounting_roles_reads_no_secret(role: Role) -> None:
    assert RoleMounts.of(role) == RoleMounts(frozenset(), frozenset())
    assert all(role not in row.readers for row in REGISTRY)


def test_the_run_pod_mounts_no_secret() -> None:
    assert Role.AGENT_RUN not in MOUNTING_ROLES


@pytest.mark.parametrize("role", sorted(MOUNTING_ROLES))
def test_a_role_mounts_factory_keys_and_whole_personal_kinds_only(role: Role) -> None:
    mounts = RoleMounts.of(role)

    assert not any(key.startswith(USER_PREFIX) for key in mounts.keys)
    assert mounts.personal <= set(PERSONAL_SECRETS)


@pytest.mark.parametrize("forge", sorted(FORGES))
def test_a_persons_forge_token_reaches_the_worker_that_pushes_with_it_and_the_writer(forge: str) -> None:
    row = find(user_entry("ada", forge=forge))
    holders = {role for role in MOUNTING_ROLES if personal_secrets(forge) in RoleMounts.of(role).personal}

    assert row is not None
    assert row.readers == holders == {Role.WORKER, Role.FORGE_WRITER}


def test_the_model_logins_reach_the_worker_alone() -> None:
    model = {personal_secrets("claude"), personal_secrets("anthropic")}

    assert {role for role in MOUNTING_ROLES if model & RoleMounts.of(role).personal} == {AGENT_ROLE}


def test_every_other_role_that_mounts_a_persons_own_secret_refuses_agent_runs() -> None:
    holders = {role for role in MOUNTING_ROLES if RoleMounts.of(role).personal} - {AGENT_ROLE}

    assert holders
    assert [role for role in holders if not agent_run_refusal({ROLE_SETTING: role})] == []


@pytest.mark.parametrize("key", ["factory-github-bot-token", "factory-gitlab-bot-token"])
def test_init_reads_the_bot_token_of_either_forge_to_fill_the_commit_identity(key: str) -> None:
    assert key in RoleMounts.of(Role.INIT).keys


def test_the_github_app_key_reaches_only_the_forge_writer_which_mints() -> None:
    holders = {role for role in MOUNTING_ROLES if "factory-github-app-private-key" in RoleMounts.of(role).keys}

    assert holders == {Role.FORGE_WRITER}


def test_the_public_receiver_mounts_its_webhook_secrets_and_the_database_url_only() -> None:
    assert RoleMounts.of(Role.WEBHOOK_RECEIVER) == RoleMounts(
        frozenset(
            {
                MOUNTED_URL_ID,
                "factory-github-app-webhook-secret",
                "factory-github-hook-webhook-secret",
                "factory-gitlab-hook-signing-key",
            }
        ),
        frozenset(),
    )


@pytest.mark.parametrize(("kind", "label"), [("notion", None), ("anthropic", "team")])
def test_a_persons_secret_lives_in_the_secret_of_its_kind(kind: str, label: str | None) -> None:
    assert personal_secrets_holding(user_secret_id(kind, "ada", label)) == f"factory-personal-{kind}"


def test_an_id_of_no_person_has_no_personal_secret() -> None:
    with pytest.raises(ValueError, match="one person"):
        personal_secrets_holding("factory-gitlab-bot-token")


def test_the_github_sign_in_app_s_secret_has_a_secret_of_its_own_that_the_admin_alone_mounts() -> None:
    assert written_secret_holding("factory-github-oauth-client-secret") == SET_UP_SECRETS
    assert {role for role in MOUNTING_ROLES if RoleMounts.of(role).set_up} == {Role.ADMIN}


@pytest.mark.parametrize("secret_id", ["factory-control-db-url", "factory-gitlab-oauth-client-secret"])
def test_the_writer_stores_no_other_secret_of_the_instance(secret_id: str) -> None:
    with pytest.raises(ValueError, match="one person"):
        written_secret_holding(secret_id)
