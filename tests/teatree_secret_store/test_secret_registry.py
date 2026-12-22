"""The secret registry is the one table of labels: the reference map, the writer's defaults and the README read it."""

import ast
import os
import re
from collections import Counter
from itertools import starmap
from pathlib import Path

import pytest

from teatree.core.sealed import references
from teatree.deploy_layout import DEPLOY_DIR
from teatree.forge_identity import entries
from teatree.forge_writer import secret_names
from teatree.secret_store import secret_registry, user_secret_ids
from teatree.secret_store.secret_registry import (
    HOST_PREFIX,
    REGISTRY,
    USER_PATTERNS,
    AccountKind,
    AdminRole,
    Lifetime,
    Scope,
    SecretStore,
    Store,
    user_secret_id,
)
from teatree.secret_store.user_secret_ids import UserSecretIdError
from tests._factory_owned import instance_sources

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src"
DEPLOY = REPO / DEPLOY_DIR
HOME = Path(secret_registry.__file__).resolve()
ENTRIES_HOME = Path(entries.__file__).resolve()
PREFIXED_NAME = re.compile(rf"{re.escape(HOST_PREFIX)}[a-z0-9]+(?:-[a-z0-9]+)*")
_TEXT_SUFFIXES = {".py", ".sh", ".yml", ".yaml", ".md", ".toml", ".json", ".tf", ".env", ""}

# The registered labels no file under src/ or deploy/ references outside the registry: each one is a known gap.
UNREFERENCED: dict[str, str] = {
    "gitlab/user/<account>/token": "read through entries.user_entry(account, forge=...) by the identity ladder",
    "github/user/<handle>/token": "read through entries.user_entry(account, forge=...) by the identity ladder",
}
# A temporary second name for the secret the row it is replaced by owns.
SHARED_ID_ALIASES = frozenset({entries.FACTORY_BOT_ENTRY})
# The containers that hold a JSON map, one key per name.
MAP_CONTAINERS = frozenset({"factory-e2e-logins"})
# Cluster ids outside the grammar that the cluster still reads; the set only shrinks.
TEMPORARY_CLUSTER_IDS: frozenset[str] = frozenset()
# Files outside the registry that still spell a host secret id; the set only shrinks.
SPELLS_HOST_IDS: frozenset[str] = frozenset()
# The names no Secret Manager secret backs yet; the set only shrinks, as each gets its secret.
NO_SECRET_ID_YET = frozenset(
    {
        "slack/user-oauth-token",
        "dev/psql",
        "host-factory-gitlab-user-fallback",
        "host-factory-gitlab-owner-pool",
        "teatree/slack-app-config-token",
        "teatree/slack-app-config-refresh",
        "teatree/slack-app-config-issued-at",
        "teatree/admin-password",
        "slack/user-id",
        "slack/bot-token",
    }
)


def _scanned_files() -> list[Path]:
    return sorted(
        path
        for root in (SRC, DEPLOY)
        for path in root.rglob("*")
        if path.is_file() and path != HOME and path.suffix in _TEXT_SUFFIXES and "__pycache__" not in path.parts
    )


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return ""


def prefixed_names(text: str) -> set[str]:
    return set(PREFIXED_NAME.findall(text))


def spelled_labels(source: str, labels: frozenset[str]) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in labels
    ]


def _constant_names() -> dict[str, set[str]]:
    names = {name: {value.label} for name, value in vars(secret_registry).items() if value in REGISTRY}
    names["INSTANCE_MODEL_ACCOUNTS"] = {row.label for row in secret_registry.INSTANCE_MODEL_ACCOUNTS.values()}
    return names


ONE_PERSONS_SECRET = re.compile(rf"{secret_registry.USER_PREFIX}(?:{'|'.join(user_secret_ids.USER_KINDS)})-[a-z0-9]")
_NOT_SHIPPED = frozenset({".git", ".venv", "node_modules", "__pycache__", "tests"})


def persons_named(text: str) -> list[str]:
    return [match.group() for match in ONE_PERSONS_SECRET.finditer(text)]


def _shipped_files() -> list[Path]:
    found = []
    for folder, dirs, files in os.walk(REPO):
        dirs[:] = [name for name in dirs if name not in _NOT_SHIPPED and not name.startswith(".")]
        found += [Path(folder) / name for name in files if Path(name).suffix in _TEXT_SUFFIXES]
    return sorted(found)


class TestTheTable:
    def test_every_label_is_registered_once(self) -> None:
        labels = [secret.label for secret in REGISTRY]

        assert len(labels) == len(set(labels))

    def test_a_temporary_label_says_what_replaces_it_and_when_it_goes_and_a_permanent_one_says_neither(self) -> None:
        for secret in REGISTRY:
            temporary = secret.lifetime is Lifetime.TEMPORARY
            assert bool(secret.replaced_by) == temporary, secret.label
            assert (secret.removal_condition is not None) == temporary, secret.label

    def test_the_three_stand_ins_are_temporary(self) -> None:
        temporary = {secret.label for secret in REGISTRY if secret.lifetime is Lifetime.TEMPORARY}

        assert temporary == {
            "host-factory-gitlab-owner-pool",
            "host-factory-gitlab-user-fallback",
            entries.FACTORY_BOT_ENTRY,
        }

    def test_a_label_read_from_secret_manager_names_its_host_secret_and_a_plain_entry_names_none(self) -> None:
        for secret in REGISTRY:
            assert bool(secret.ids.on(SecretStore.HOST)) == (secret.store is not Store.ENTRY), secret.label

    def test_a_host_id_carries_the_host_prefix(self) -> None:
        assert all(name.startswith(HOST_PREFIX) for name in secret_registry.secret_ids(SecretStore.HOST))

    def test_every_cluster_id_follows_the_grammar(self) -> None:
        loose = {
            name
            for name in secret_registry.secret_ids(SecretStore.CLUSTER)
            if not secret_registry.PLATFORM_ID.fullmatch(name) and name not in secret_registry.USER_PATTERNS
        }

        assert loose == TEMPORARY_CLUSTER_IDS

    def test_every_name_maps_to_one_secret_id_and_no_two_names_share_one(self) -> None:
        aliases = {secret.label: secret for secret in REGISTRY if secret.label in SHARED_ID_ALIASES}
        for store in SecretStore:
            owners = Counter(
                secret_id
                for secret in REGISTRY
                if secret.label not in SHARED_ID_ALIASES and (secret_id := secret.ids.on(store))
            )
            assert [name for name, count in owners.items() if count > 1 and name not in MAP_CONTAINERS] == [], store
        for alias in aliases.values():
            owner = secret_registry.find(alias.replaced_by)
            assert alias.lifetime is Lifetime.TEMPORARY
            assert owner is not None
            assert alias.ids == owner.ids

    def test_only_the_names_no_secret_backs_yet_lack_a_cluster_id(self) -> None:
        assert {secret.label for secret in REGISTRY if not secret.ids.cluster} == NO_SECRET_ID_YET

    def test_the_platform_containers_are_the_catalogues(self) -> None:
        cluster = secret_registry.secret_ids(SecretStore.CLUSTER)
        platform = {name for name in cluster if secret_registry.PLATFORM_ID.fullmatch(name)}

        assert platform == {
            "factory-github-app-private-key",
            "factory-github-app-webhook-secret",
            "factory-github-bot-token",
            "factory-github-hook-webhook-secret",
            "factory-gitlab-hook-signing-key",
            "factory-gitlab-bot-token",
            "factory-gitlab-oauth-client-secret",
            "factory-github-oauth-client-secret",
            "factory-skill-source-key",
            "factory-skill-source-known-hosts",
            "factory-slack-bot-token",
            "factory-slack-app-token",
            "factory-slack-oauth-client-id",
            "factory-slack-oauth-client-secret",
            "factory-notion-token",
            "factory-sentry-token",
            "factory-outlook-tenant-id",
            "factory-outlook-client-id",
            "factory-outlook-client-secret",
            "factory-e2e-logins",
            "factory-control-db-url",
            "factory-decision-model-account-id",
            "factory-decision-model-api-key",
            "factory-model-api-key",
            "factory-model-login",
        }

    @pytest.mark.parametrize(
        ("name", "container"),
        [
            (entries.PAT_ENTRY, "factory-gitlab-bot-token"),
            ("gitlab/oauth-app", "factory-gitlab-oauth-client-secret"),
            ("github/oauth-app", "factory-github-oauth-client-secret"),
            ("e2e/test-login-password", "factory-e2e-logins"),
            ("decision-model/api-key", "factory-decision-model-api-key"),
            ("decision-model/account-id", "factory-decision-model-account-id"),
            ("anthropic/ada.byron--max_1/oauth-token", "factory-user-claude-ada-byron--max_1"),
            ("anthropic/ada-byron--team/api-key", "factory-user-anthropic-ada-byron--team"),
            (entries.user_entry("ada.byron"), "factory-user-gitlab-ada-byron"),
            ("gitlab/user/ada.byron/approval-consent", "factory-user-gitlab-ada-byron--consent"),
            ("dev/psql", None),
            ("nobody/knows-this", None),
        ],
    )
    def test_a_name_finds_its_cluster_container(self, name: str, container: str | None) -> None:
        assert secret_registry.cluster_id(name) == container

    def test_a_per_person_secret_is_named_kind_first_by_its_handle(self) -> None:
        assert user_secret_ids.USER_KINDS == ("gitlab", "github", "claude", "anthropic", "slack", "notion", "microsoft")
        assert user_secret_id("gitlab", " @Ada.Byron ") == "factory-user-gitlab-ada-byron"
        assert user_secret_id("gitlab", "jane..doe") == "factory-user-gitlab-jane-doe"
        assert user_secret_id("claude", "jane_doe", "max") == "factory-user-claude-jane_doe--max"
        assert user_secret_id("slack", "Jane.Doe") == "factory-user-slack-jane-doe"
        assert user_secret_id("notion", "jane") == "factory-user-notion-jane"
        assert user_secret_id("microsoft", "jane") == "factory-user-microsoft-jane"
        assert user_secret_id("github", "Jane.Doe") == "factory-user-github-jane-doe"
        assert {
            "factory-user-gitlab-<handle>",
            "factory-user-github-<handle>",
            "factory-user-claude-<handle>--<label>",
            "factory-user-anthropic-<handle>--<label>",
            "factory-user-slack-<handle>",
            "factory-user-notion-<handle>",
            "factory-user-microsoft-<handle>",
            "factory-user-gitlab-<handle>--consent",
        } == secret_registry.USER_PATTERNS
        assert secret_registry.GITLAB_ADMIN_POOL.replaced_by == "factory-user-gitlab-<handle>"
        assert secret_registry.GITLAB_USER_FALLBACK.replaced_by == "factory-user-gitlab-<handle>"

    @pytest.mark.parametrize(
        ("kind", "handle", "label"),
        [
            ("bitbucket", "jane", ""),
            ("github", "jane", "work"),
            ("gitlab", "jane@example.com", ""),
            ("gitlab", "", ""),
            ("gitlab", "@@jane", ""),
            ("gitlab", "-jane", ""),
            ("gitlab", "jane-", ""),
            ("gitlab", "j" * 201, ""),
            ("gitlab", "jane", "max"),
            ("slack", "jane", "work"),
            ("notion", "jane", "work"),
            ("claude", "jane", ""),
            ("claude", "jane", "max-2"),
            ("claude", "jane", "Max"),
            ("anthropic", "j" * 200, "x" * 40),
        ],
    )
    def test_a_kind_a_handle_or_a_label_outside_the_grammar_is_refused(
        self, kind: str, handle: str, label: str
    ) -> None:
        with pytest.raises(UserSecretIdError):
            user_secret_id(kind, handle, label)

    def test_a_claude_account_without_its_label_names_no_container(self) -> None:
        with pytest.raises(UserSecretIdError):
            secret_registry.cluster_id("anthropic/ada.byron/oauth-token")

    def test_every_row_says_what_it_is_for_and_who_reads_it(self) -> None:
        for secret in REGISTRY:
            assert secret.purpose, secret.label
            assert secret.consumer, secret.label
            assert isinstance(secret.admin_role, AdminRole)

    @pytest.mark.parametrize(
        ("name", "label"),
        [
            (entries.user_entry("alice"), entries.user_entry("<account>")),
            ("anthropic/bob/oauth-token", "anthropic/<label>/oauth-token"),
            ("anthropic/bob/api-key", "anthropic/<label>/api-key"),
            (entries.PAT_ENTRY, entries.PAT_ENTRY),
        ],
    )
    def test_a_stored_name_finds_its_row_by_its_label_or_through_a_pattern(self, name: str, label: str) -> None:
        found = secret_registry.find(name)

        assert found is not None
        assert found.label == label

    def test_a_name_no_row_covers_finds_nothing(self) -> None:
        assert secret_registry.find("anthropic/bob/unknown-kind") is None
        assert secret_registry.find("nobody/knows-this") is None

    def test_the_core_rows_are_exactly_the_entries_core_always_references(self) -> None:
        assert secret_registry.CORE_FIXED_LABELS == references._FIXED_ENTRIES


class TestTheDeployedSlackApp:
    @pytest.mark.parametrize(
        ("name", "container"),
        [("factory/slack-bot", "factory-slack-bot-token"), ("factory/slack-app", "factory-slack-app-token")],
    )
    def test_each_token_the_deployed_instance_reads_names_its_cluster_container(
        self, name: str, container: str
    ) -> None:
        assert secret_registry.cluster_id(name) == container
        assert secret_registry.cluster_id_of(secret_registry.find(name).ids.host) == container

    def test_the_deployed_ref_is_what_both_rows_say_and_the_host_ref_is_another_app(self) -> None:
        assert secret_registry.SLACK_BOT.deployed_label.removesuffix("-bot") == secret_registry.DEPLOYED_SLACK_REF
        assert secret_registry.SLACK_APP.deployed_label.removesuffix("-app") == secret_registry.DEPLOYED_SLACK_REF
        assert secret_registry.DEPLOYED_SLACK_REF != secret_registry.HOST_SLACK_REF

    def test_the_cluster_reads_the_deployed_names_and_the_host_its_own(self) -> None:
        cluster = secret_registry.secret_manager_references(SecretStore.CLUSTER)

        assert cluster["factory/slack-bot"] == "factory-slack-bot-token"
        assert "host-factory/slack-bot" not in cluster
        host = secret_registry.secret_manager_references(SecretStore.HOST)
        assert host["host-factory/slack-bot"] == "host-factory-slack-bot-token"
        assert not [name for name in host if name.startswith(secret_registry.DEPLOYED_SLACK_REF)]
        assert secret_registry.SLACK_BOT.name_on(SecretStore.CLUSTER) == "factory/slack-bot"
        assert secret_registry.SLACK_BOT.name_on(SecretStore.HOST) == "host-factory/slack-bot"


class TestTheAccountKindRule:
    """A service account's secret is a factory secret, a user account's a user secret."""

    def test_a_cluster_id_names_its_account_kind_by_its_prefix(self) -> None:
        assert AccountKind.of("factory-user-claude-ada--max") is AccountKind.USER
        assert AccountKind.of("factory-gitlab-bot-token") is AccountKind.SERVICE
        assert AccountKind.of("host-factory-gitlab-owner-pool") is None

    def test_every_cluster_id_is_a_factory_or_a_user_secret(self) -> None:
        assert {
            secret.label for secret in REGISTRY if secret.ids.cluster and not AccountKind.of(secret.ids.cluster)
        } == set()

    def test_a_persons_account_is_a_user_secret_and_a_user_secret_is_a_persons_account(self) -> None:
        broken = {
            secret.label
            for secret in REGISTRY
            if secret.ids.cluster
            and (AccountKind.of(secret.ids.cluster) is AccountKind.USER) != (secret.scope is Scope.PER_ADMIN)
        }

        assert broken == set()

    def test_the_claude_logins_and_the_api_keys_are_each_persons_own(self) -> None:
        for secret in (secret_registry.CLAUDE_LOGIN, secret_registry.ANTHROPIC_API_KEY):
            assert AccountKind.of(secret.ids.cluster) is AccountKind.USER
            assert secret.scope is Scope.PER_ADMIN
            assert secret.lifetime is Lifetime.PERMANENT

    def test_a_shared_container_with_no_cluster_id_is_temporary_and_says_which_user_secret_replaces_it(self) -> None:
        shared = [secret for secret in REGISTRY if secret.ids.host and not secret.ids.cluster]

        assert {secret.label for secret in shared} == {
            "host-factory-gitlab-owner-pool",
            "host-factory-gitlab-user-fallback",
        }
        for secret in shared:
            assert secret.lifetime is Lifetime.TEMPORARY, secret.label
            assert secret.replaced_by in USER_PATTERNS, secret.label


class TestWhatIsDerived:
    def test_the_writers_defaults_are_the_registrys_secret_ids(self) -> None:
        assert (
            secret_names.DEFAULT_GITLAB_BOT_NAME == secret_registry.GITLAB_BOT.ids.host == "host-factory-gitlab-token"
        )
        assert secret_names.SLACK_BOT_NAME == secret_registry.SLACK_BOT.ids.host == "host-factory-slack-bot-token"
        assert secret_registry.GITLAB_USER_FALLBACK.ids.host == secret_names.DEFAULT_USER_FALLBACK_NAME
        assert secret_registry.GITLAB_ADMIN_POOL.ids.host == secret_names.DEFAULT_OWNER_POOL_NAME


class TestOneHome:
    def test_no_overlay_module_outside_the_registry_spells_a_registered_label(self) -> None:
        labels = frozenset(
            {secret.label for secret in REGISTRY}
            | secret_registry.secret_ids(SecretStore.HOST)
            | secret_registry.secret_ids(SecretStore.CLUSTER)
        )
        spelled = {
            str(path.relative_to(SRC)): lines
            for path in instance_sources()
            if path not in {HOME, ENTRIES_HOME} and "migrations" not in path.parts
            if (lines := spelled_labels(path.read_text(encoding="utf-8"), labels))
        }

        assert spelled == {}

    def test_no_file_outside_the_registry_spells_a_per_person_secret_id(self) -> None:
        spelled = [str(path.relative_to(REPO)) for path in _scanned_files() if "factory-user-" in _text(path)]

        assert spelled == []

    def test_only_the_listed_files_spell_a_host_secret_id(self) -> None:
        host = secret_registry.secret_ids(SecretStore.HOST)
        spelling = {str(path.relative_to(REPO)) for path in _scanned_files() if prefixed_names(_text(path)) & host}

        assert spelling == SPELLS_HOST_IDS

    def test_the_scan_sees_a_label_spelled_as_a_plain_string(self) -> None:
        assert spelled_labels('KEY = "sentry/token"\n', frozenset({"sentry/token"})) == [1]
        assert spelled_labels('"""Reads sentry/token from the store."""\n', frozenset({"sentry/token"})) == []

    def test_every_prefixed_name_in_the_code_and_the_deploy_files_is_registered(self) -> None:
        known = secret_registry.secret_ids(SecretStore.HOST)
        unknown = {
            str(path.relative_to(REPO)): sorted(names)
            for path in _scanned_files()
            if (names := prefixed_names(_text(path)) - known)
        }

        assert unknown == {}

    def test_the_prefix_scan_reads_whole_names_in_shell_markdown_and_python(self) -> None:
        text = 'S="${X:-host-factory-new-thing}"\n| `host-factory-other` |\nNAME = "host-factory-third-one"\n'

        assert prefixed_names(text) == {"host-factory-new-thing", "host-factory-other", "host-factory-third-one"}

    def test_every_registered_label_is_referenced_outside_the_registry(self) -> None:
        corpus = "\n".join(_text(path) for path in _scanned_files())
        constants = _constant_names()
        unreferenced = {
            secret.label
            for secret in REGISTRY
            if secret.label not in corpus
            and not (secret.is_pattern and secret.label.split("<", 1)[0] in corpus)
            and not any(secret_id and secret_id in corpus for secret_id in (secret.ids.host, secret.ids.cluster))
            and not any(
                re.search(rf"\bsecret_registry\.{name}\b|\bimport\b[^\n]*\b{name}\b", corpus)
                for name, labels in constants.items()
                if secret.label in labels
            )
        }

        assert unreferenced == set(UNREFERENCED)


class TestNoPersonInDeployment:
    """Deployment files mount personal credentials dynamically."""

    def test_a_mount_that_projects_one_persons_key_is_flagged(self) -> None:
        manifest = "- secret:\n    name: factory-users-slack\n    items:\n    - key: factory-user-slack-ada-byron\n"

        assert persons_named(manifest) == ["factory-user-slack-a"]

    def test_a_prefix_find_a_pattern_and_the_synced_secret_name_are_not(self) -> None:
        text = "regexp: ^factory-user-slack-\nfactory-user-gitlab-<handle>\nname: factory-users-claude\n"

        assert persons_named(text) == []

    def test_no_shipped_file_names_one_persons_secret(self) -> None:
        named = {str(path.relative_to(REPO)) for path in _shipped_files() if persons_named(_text(path))}

        assert named == set()


class TestTheIdsFile:
    def test_every_per_person_pattern_is_listed_whether_or_not_a_row_reads_it_yet(self) -> None:
        listed = set(secret_registry.cluster_ids_file().splitlines())

        assert listed >= secret_registry.USER_PATTERNS


_LOOK_ALIKE_HANDLES = (
    "ada",
    "consent",
    "consent-ada",
    "ada-consent",
    "gitlab-ada",
    "gitlab-consent-ada",
    "claude-ada",
    "anthropic-ada",
    "ada_max",
    "max",
)


def _every_person_secret() -> list[tuple[str, str, str | None]]:
    triples: list[tuple[str, str, str | None]] = []
    for kind in user_secret_ids.STORED_KINDS:
        labels = ("max", "team", "consent", "a_b") if kind in user_secret_ids.LABELLED_KINDS else (None,)
        triples.extend((kind, handle, label) for handle in _LOOK_ALIKE_HANDLES for label in labels)
    return triples


class TestAPersonsApprovalConsent:
    def test_it_is_a_stored_kind_that_cannot_be_saved_on_the_secrets_page(self) -> None:
        assert user_secret_ids.CONSENT_KIND in user_secret_ids.STORED_KINDS
        assert secret_registry.CONSENT_KIND not in user_secret_ids.USER_KINDS

    def test_its_id_rides_the_gitlab_prefix_and_names_only_its_owner(self) -> None:
        assert user_secret_id(secret_registry.CONSENT_KIND, "ada") == "factory-user-gitlab-ada--consent"
        assert user_secret_ids.user_secret_owners("factory-user-gitlab-ada--consent") == [
            (secret_registry.CONSENT_KIND, "ada", None)
        ]

    def test_a_gitlab_token_of_a_handle_that_starts_with_consent_is_never_someones_consent(self) -> None:
        assert user_secret_id("gitlab", "consent-ada") == "factory-user-gitlab-consent-ada"
        assert user_secret_ids.user_secret_owners("factory-user-gitlab-consent-ada") == [
            ("gitlab", "consent-ada", None)
        ]

    def test_its_registry_entry_finds_the_consent_container(self) -> None:
        name = secret_registry.GITLAB_APPROVAL_CONSENT.instance("ada.byron")

        assert secret_registry.find(name) is secret_registry.GITLAB_APPROVAL_CONSENT
        assert secret_registry.cluster_id(name) == "factory-user-gitlab-ada-byron--consent"


class TestNoTwoPersonSecretsShareAnId:
    def test_every_kind_handle_and_label_gives_its_own_id(self) -> None:
        ids = Counter(starmap(user_secret_id, _every_person_secret()))

        assert [secret_id for secret_id, count in ids.items() if count > 1] == []

    def test_every_id_is_owned_by_exactly_the_secret_it_was_built_for(self) -> None:
        wrong = {
            triple: owners
            for triple in _every_person_secret()
            if (owners := user_secret_ids.user_secret_owners(user_secret_id(*triple))) != [triple]
        }

        assert wrong == {}


class TestAHandleIsReadAsEveryIdSpellsIt:
    def test_dots_case_and_runs_of_hyphens_read_the_same(self) -> None:
        assert user_secret_ids.normalized_handle("Ada.Byron") == user_secret_ids.normalized_handle("ada--byron")
        assert user_secret_ids.normalized_handle("ada.byron") != user_secret_ids.normalized_handle("ada.byron2")


class TestAnIdIsAnInstanceOfItsOwnKindsPatternOnly:
    def test_a_consent_is_not_a_gitlab_token_and_a_gitlab_token_is_not_a_consent(self) -> None:
        consent = secret_registry.user_secret_id(secret_registry.CONSENT_KIND, "ada")
        token = secret_registry.user_secret_id("gitlab", "consent-ada")
        consent_pattern = secret_registry.user_pattern(secret_registry.CONSENT_KIND)
        token_pattern = secret_registry.user_pattern("gitlab")

        assert user_secret_ids.is_user_pattern_instance(consent_pattern, consent)
        assert not user_secret_ids.is_user_pattern_instance(token_pattern, consent)
        assert user_secret_ids.is_user_pattern_instance(token_pattern, token)
        assert not user_secret_ids.is_user_pattern_instance(consent_pattern, token)

    def test_every_id_is_an_instance_of_exactly_one_pattern(self) -> None:
        for kind in user_secret_ids.STORED_KINDS:
            label = "main" if kind in user_secret_ids.LABELLED_KINDS else None
            for handle in ("ada", "consent-ada", "ada-consent", "gitlab-ada"):
                secret_id = secret_registry.user_secret_id(kind, handle, label)
                matching = [
                    p for p in secret_registry.USER_PATTERNS if user_secret_ids.is_user_pattern_instance(p, secret_id)
                ]
                assert matching == [secret_registry.user_pattern(kind)], (kind, handle, matching)
