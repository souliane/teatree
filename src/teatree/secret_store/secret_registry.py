"""Every secret label the factory names, and what each is for; a row holds a label and its facts, never a value.

The mounted reader, the forge writer's defaults, the README secret table and the audit all read this table.
The GitLab entry names stay spelled in ``forge_identity.entries``; this table registers them.
A row's cluster id is the ``factory-`` Secret Manager container it is read from; its host id is the hand-made
``host-factory-`` one.

A service account's secret is a factory secret and a person's own account is a user secret;
:meth:`AccountKind.of` reads which from the cluster id's prefix.
"""

import re
import sys
from enum import StrEnum

from teatree.config.control_database import MOUNTED_URL_ID, URL_SETTING
from teatree.config.operator_oauth_apps import GITHUB_SIGN_IN_ENTRY
from teatree.config.settings_agent import DECISION_MODEL_ACCOUNT_ENTRY, DECISION_MODEL_KEY_ENTRY
from teatree.deploy_roles import Role
from teatree.forge_identity import entries
from teatree.secret_store.secret_label import (
    EVERY_MOUNTING_ROLE,
    AdminRole,
    Lifetime,
    RemovalCondition,
    Scope,
    SecretIds,
    SecretLabel,
    SecretStore,
    Store,
)
from teatree.secret_store.user_secret_ids import (
    CONSENT_KIND,
    PREFIX,
    USER_PATTERNS,
    USER_PREFIX,
    user_pattern,
    user_secret_id,
)
from teatree.utils.consent_entry import approval_consent_entry
from teatree.utils.mounted_secrets import MODEL_CREDENTIAL_IDS, SKILL_SOURCE_KEY_ID, SKILL_SOURCE_KNOWN_HOSTS_ID

HOST_PREFIX = "host-factory-"
PLATFORM_ID = re.compile(rf"{PREFIX}(?!user-)[a-z0-9]+(?:-[a-z0-9]+)+")


class AccountKind(StrEnum):
    SERVICE = "service"
    USER = "user"

    @classmethod
    def of(cls, secret_id: str) -> "AccountKind | None":
        """A person's own account is a user secret (``factory-user-``), any other a factory secret (``factory-``)."""
        if secret_id.startswith(USER_PREFIX):
            return cls.USER
        return cls.SERVICE if secret_id.startswith(PREFIX) else None


NO_ID = SecretIds()
E2E_LOGINS_ID = f"{PREFIX}e2e-logins"
MAP_CONTAINERS = frozenset({E2E_LOGINS_ID})


MODEL_READERS = frozenset({Role.WORKER})
INTEGRATION_READERS = frozenset({Role.ADMIN, Role.WORKER, Role.MCP})
NO_ROLE: frozenset[Role] = frozenset()


def _reference(
    label: str,
    ids: SecretIds,
    purpose: str,
    readers: frozenset[Role] = EVERY_MOUNTING_ROLE,
    deployed_label: str = "",
) -> SecretLabel:
    return SecretLabel(
        label,
        ids,
        Store.REFERENCE,
        purpose,
        AdminRole.DEVOPS,
        readers,
        Scope.EVERY_VENUE,
        deployed_label=deployed_label,
    )


def _core_entry(label: str, purpose: str, admin_role: AdminRole) -> SecretLabel:
    return SecretLabel(label, NO_ID, Store.ENTRY, purpose, admin_role, NO_ROLE, Scope.WORKSTATION)


GITLAB_BOT = _reference(
    entries.PAT_ENTRY,
    SecretIds("host-factory-gitlab-token", "factory-gitlab-bot-token"),
    "the factory GitLab bot's token: the runtime git identity and the writer's comments on product repositories",
)
GITLAB_BOT_ALIAS = SecretLabel(
    entries.FACTORY_BOT_ENTRY,
    GITLAB_BOT.ids,
    Store.REFERENCE,
    "a second name for the bot's token, under which the factory's own merge requests are authored",
    AdminRole.DEVOPS,
    frozenset({Role.WORKER, Role.FORGE_WRITER}),
    Scope.EVERY_VENUE,
    Lifetime.TEMPORARY,
    replaced_by=entries.PAT_ENTRY,
    removal_condition=RemovalCondition.REFERENCES_READ,
)
GITHUB_BOT = SecretLabel(
    "github/token",
    SecretIds(cluster="factory-github-bot-token"),
    Store.ENTRY,
    "the factory's GitHub token, which the GitHub code host reads; an instance that mounts none has no GitHub host",
    AdminRole.DEVOPS,
    INTEGRATION_READERS | {Role.INIT},
    Scope.EVERY_VENUE,
    optional=True,
)
GITHUB_APP_KEY = SecretLabel(
    "github/app-private-key",
    SecretIds(cluster="factory-github-app-private-key"),
    Store.ENTRY,
    "the factory GitHub App's private key: the forge writer alone mints the App's short-lived installation tokens",
    AdminRole.DEVOPS,
    frozenset({Role.FORGE_WRITER}),
    Scope.EVERY_VENUE,
    optional=True,
)
SKILL_SOURCE_KEY = SecretLabel(
    "skill-source/ssh-key",
    SecretIds(cluster=SKILL_SOURCE_KEY_ID),
    Store.ENTRY,
    "the read-only access key init reaches the instance's private skill sources with over SSH",
    AdminRole.DEVOPS,
    frozenset({Role.INIT}),
    Scope.EVERY_VENUE,
    optional=True,
)
SKILL_SOURCE_KNOWN_HOSTS = SecretLabel(
    "skill-source/known-hosts",
    SecretIds(cluster=SKILL_SOURCE_KNOWN_HOSTS_ID),
    Store.ENTRY,
    "the pinned host keys init checks a private skill source's SSH server against",
    AdminRole.DEVOPS,
    frozenset({Role.INIT}),
    Scope.EVERY_VENUE,
    optional=True,
)
WEBHOOK_RECEIVER_ALONE = frozenset({Role.WEBHOOK_RECEIVER})


def _webhook_secret(
    label: str, cluster: str, purpose: str, readers: frozenset[Role] = WEBHOOK_RECEIVER_ALONE
) -> SecretLabel:
    ids = SecretIds(cluster=cluster)
    return SecretLabel(label, ids, Store.ENTRY, purpose, AdminRole.DEVOPS, readers, Scope.EVERY_VENUE, optional=True)


GITHUB_APP_WEBHOOK = _webhook_secret(
    "github/app-webhook-secret",
    "factory-github-app-webhook-secret",
    "the factory GitHub App's webhook secret: the receiver checks the App's deliveries against it",
)
GITHUB_HOOK_WEBHOOK = _webhook_secret(
    "github/hook-webhook-secret",
    "factory-github-hook-webhook-secret",
    "the secret of the factory's GitHub repository and organization hooks, which their connect command sets",
    frozenset({Role.WEBHOOK_RECEIVER, Role.ADMIN}),
)
GITLAB_HOOK_WEBHOOK = _webhook_secret(
    entries.HOOK_SIGNING_ENTRY,
    "factory-gitlab-hook-signing-key",
    "the signing key (whsec_) of the factory's GitLab project hooks: the receiver checks each delivery's signature",
)
SLACK_BOT = _reference(
    "host-factory/slack-bot",
    SecretIds("host-factory-slack-bot-token", "factory-slack-bot-token"),
    "the factory Slack app's bot token; the deployed instance reads it under its deployed label",
    deployed_label="factory/slack-bot",
)
#: The default entry prefix of the deployed instance's Slack app: it reads `<ref>-bot` and `<ref>-app` from the rows'
#: mounted `factory-slack-*` containers.
DEPLOYED_SLACK_REF = SLACK_BOT.deployed_label.removesuffix("-bot")
#: The prefix of the host's own Slack app, which no deployed default names.
HOST_SLACK_REF = SLACK_BOT.label.removesuffix("-bot")
SLACK_APP = _reference(
    "host-factory/slack-app",
    SecretIds("host-factory-slack-app-token", "factory-slack-app-token"),
    "the factory Slack app's app-level token (Socket Mode); the deployed instance reads it under its deployed label",
    EVERY_MOUNTING_ROLE - {Role.FORGE_WRITER},
    deployed_label="factory/slack-app",
)
SLACK_CONNECT_CLIENT_ID = _reference(
    "host-factory/slack-oauth-client-id",
    SecretIds("host-factory-slack-oauth-client-id", "factory-slack-oauth-client-id"),
    "the factory Slack app's OAuth client id, which the Connect Slack button sends a person to Slack with",
    frozenset({Role.ADMIN}),
)
SLACK_CONNECT_CLIENT_SECRET = _reference(
    "host-factory/slack-oauth-client-secret",
    SecretIds("host-factory-slack-oauth-client-secret", "factory-slack-oauth-client-secret"),
    "the factory Slack app's OAuth client secret, which turns a person's one-time code into their own token",
    frozenset({Role.ADMIN}),
)
NOTION = _reference(
    "notion/integration-token",
    SecretIds("host-factory-notion-token", "factory-notion-token"),
    "the factory's own Notion service account",
    INTEGRATION_READERS,
)
SENTRY = _reference(
    "sentry/token",
    SecretIds("host-factory-sentry-api-token", "factory-sentry-token"),
    "the factory's Sentry read token",
    INTEGRATION_READERS,
)
OUTLOOK_TENANT_ID = _reference(
    "outlook/tenant-id",
    SecretIds("host-factory-outlook-tenant-id", "factory-outlook-tenant-id"),
    "the Outlook application registration's tenant",
    INTEGRATION_READERS,
)
OUTLOOK_CLIENT_ID = _reference(
    "outlook/client-id",
    SecretIds("host-factory-outlook-client-id", "factory-outlook-client-id"),
    "the Outlook application registration's client id",
    INTEGRATION_READERS,
)
OUTLOOK_CLIENT_SECRET = _reference(
    "outlook/client-secret",
    SecretIds("host-factory-outlook-client-secret", "factory-outlook-client-secret"),
    "the Outlook application registration's secret",
    INTEGRATION_READERS,
)
GITLAB_USER_FALLBACK = SecretLabel(
    "host-factory-gitlab-user-fallback",
    SecretIds(host="host-factory-gitlab-user-fallback"),
    Store.READ_BY_ID,
    "a person's token the writer uses, until a date, on the repositories the bot cannot write",
    AdminRole.DEVOPS,
    frozenset({Role.FORGE_WRITER}),
    Scope.DEPLOYED_VENUE,
    Lifetime.TEMPORARY,
    replaced_by=user_pattern("gitlab"),
    removal_condition=RemovalCondition.PER_ADMIN_GITLAB_CONTAINERS,
)
GITLAB_ADMIN_POOL = SecretLabel(
    "host-factory-gitlab-owner-pool",
    SecretIds(host="host-factory-gitlab-owner-pool"),
    Store.READ_BY_ID,
    "the admins' own tokens, shared in one container, for the approve and merge the bot may not do itself",
    AdminRole.DEVOPS,
    frozenset({Role.FORGE_WRITER}),
    Scope.DEPLOYED_VENUE,
    Lifetime.TEMPORARY,
    replaced_by=user_pattern("gitlab"),
    removal_condition=RemovalCondition.PER_ADMIN_GITLAB_CONTAINERS,
)
GITLAB_SIGN_IN = SecretLabel(
    entries.OAUTH_APP_ENTRY,
    SecretIds(cluster="factory-gitlab-oauth-client-secret"),
    Store.ENTRY,
    "the secret of the GitLab application the dashboard signs an operator in with",
    AdminRole.ADMIN,
    frozenset({Role.ADMIN}),
    Scope.DEPLOYED_VENUE,
)
GITHUB_SIGN_IN = SecretLabel(
    GITHUB_SIGN_IN_ENTRY,
    SecretIds(cluster="factory-github-oauth-client-secret"),
    Store.ENTRY,
    "the secret of the GitHub app the dashboard signs people in with, which its Connect GitHub page stores",
    AdminRole.ADMIN,
    frozenset({Role.ADMIN}),
    Scope.DEPLOYED_VENUE,
    optional=True,
    set_up=True,
)
CONTROL_DB_URL = SecretLabel(
    URL_SETTING,
    SecretIds(cluster=MOUNTED_URL_ID),
    Store.ENTRY,
    "the control database's PostgreSQL URL, password included, which every role that opens the database reads",
    AdminRole.DEVOPS,
    # The receiver stores each delivery as a row, so it opens it too.
    EVERY_MOUNTING_ROLE | WEBHOOK_RECEIVER_ALONE,
    Scope.DEPLOYED_VENUE,
)
DECISION_MODEL_KEY = SecretLabel(
    DECISION_MODEL_KEY_ENTRY,
    SecretIds(cluster=f"{PREFIX}decision-model-api-key"),
    Store.ENTRY,
    "the decision API's key, which the worker sends with each question it asks that model",
    AdminRole.DEVOPS,
    MODEL_READERS,
    Scope.EVERY_VENUE,
    optional=True,
)
DECISION_MODEL_ACCOUNT = SecretLabel(
    DECISION_MODEL_ACCOUNT_ENTRY,
    SecretIds(cluster=f"{PREFIX}decision-model-account-id"),
    Store.ENTRY,
    "the account the decision API's URL names, stored beside its key",
    AdminRole.DEVOPS,
    MODEL_READERS,
    Scope.EVERY_VENUE,
    optional=True,
)
DEV_DB_PASSWORD = SecretLabel(
    "dev/psql",
    NO_ID,
    Store.ENTRY,
    "the development database password, for importing a remote dump",
    AdminRole.ADMIN,
    NO_ROLE,
    Scope.WORKSTATION,
)
E2E_LOGIN = SecretLabel(
    "e2e/test-login-password",
    SecretIds(cluster=E2E_LOGINS_ID),
    Store.ENTRY,
    "the one test login every e2e run signs in with",
    AdminRole.ADMIN,
    frozenset({Role.WORKER}),
    Scope.EVERY_VENUE,
)
GITLAB_USER_TOKENS = SecretLabel(
    entries.user_entry("<account>"),
    SecretIds(cluster=user_pattern("gitlab")),
    Store.ENTRY,
    "one person's own GitLab token: the identity ladder's person rung, and the writer's acts in their name",
    AdminRole.ADMIN,
    frozenset({Role.WORKER, Role.FORGE_WRITER}),
    Scope.PER_ADMIN,
)
GITHUB_USER_TOKENS = SecretLabel(
    "github/user/<handle>/token",
    SecretIds(cluster=user_pattern("github")),
    Store.ENTRY,
    "one person's own GitHub token: the identity ladder's person rung, and the writer's acts in their name",
    AdminRole.ADMIN,
    frozenset({Role.WORKER, Role.FORGE_WRITER}),
    Scope.PER_ADMIN,
)
GITLAB_APPROVAL_CONSENT = SecretLabel(
    approval_consent_entry("gitlab", "<handle>"),
    SecretIds(cluster=user_pattern(CONSENT_KIND)),
    Store.ENTRY,
    "one person's GitLab approval consent: the OAuth tokens it issued, rewritten at each refresh",
    AdminRole.ADMIN,
    frozenset({Role.ADMIN, Role.FORGE_WRITER, Role.MCP}),
    Scope.PER_ADMIN,
)
SLACK_USER_TOKENS = SecretLabel(
    "slack/user/<handle>/token",
    SecretIds(cluster=user_pattern("slack")),
    Store.ENTRY,
    "one admin's own Slack user token, for the reads the bot token cannot do",
    AdminRole.ADMIN,
    frozenset({Role.WORKER, Role.SLACK_LISTENER}),
    Scope.PER_ADMIN,
)
NOTION_USER_TOKENS = SecretLabel(
    "notion/user/<handle>/token",
    SecretIds(cluster=user_pattern("notion")),
    Store.ENTRY,
    "one person's own Notion integration token, for the tables shared with their integration",
    AdminRole.ADMIN,
    frozenset({Role.WORKER, Role.MCP}),
    Scope.PER_ADMIN,
)
MICROSOFT_USER_TOKENS = SecretLabel(
    "microsoft/user/<handle>/refresh-token",
    SecretIds(cluster=user_pattern("microsoft")),
    Store.ENTRY,
    "one person's own Microsoft refresh token, for their mail and calendar",
    AdminRole.ADMIN,
    frozenset({Role.WORKER, Role.MCP}),
    Scope.PER_ADMIN,
)
CLAUDE_LOGIN = SecretLabel(
    "anthropic/<label>/oauth-token",
    SecretIds(cluster=user_pattern("claude")),
    Store.ENTRY,
    "one person's own Claude login, entered on the dashboard's secrets page",
    AdminRole.ADMIN,
    MODEL_READERS,
    Scope.PER_ADMIN,
)
ANTHROPIC_API_KEY = SecretLabel(
    "anthropic/<label>/api-key",
    SecretIds(cluster=user_pattern("anthropic")),
    Store.ENTRY,
    "one person's own Anthropic API key, entered on the dashboard's secrets page",
    AdminRole.ADMIN,
    MODEL_READERS,
    Scope.PER_ADMIN,
)
INSTANCE_MODEL_ACCOUNTS = {
    kind: SecretLabel(
        label,
        SecretIds(cluster=MODEL_CREDENTIAL_IDS[kind]),
        Store.ENTRY,
        purpose,
        AdminRole.DEVOPS,
        MODEL_READERS,
        Scope.DEPLOYED_VENUE,
        optional=True,
    )
    for kind, label, purpose in (
        ("oauth", "model/subscription", "the instance subscription login"),
        ("api_key", "model/api-key", "the instance model API key"),
    )
}
_CORE_FIXED = (
    _core_entry(
        "teatree/slack-app-config-token", "the Slack app configuration token, rotated by use", AdminRole.FACTORY
    ),
    _core_entry("teatree/slack-app-config-refresh", "the refresh token of that configuration token", AdminRole.FACTORY),
    _core_entry("teatree/slack-app-config-issued-at", "when that configuration token was issued", AdminRole.FACTORY),
    _core_entry("teatree/admin-password", "the dashboard's first admin password", AdminRole.ADMIN),
    _core_entry("slack/user-id", "the Slack user id the bot writes to", AdminRole.ADMIN),
    _core_entry("slack/bot-token", "core's default Slack bot token entry", AdminRole.ADMIN),
)
CORE_SLACK_USER_TOKEN = _core_entry(
    "slack/user-oauth-token",
    "core's one Slack user token of a one-person install; the factory reads each admin's own instead",
    AdminRole.ADMIN,
)
CORE_FIXED_LABELS = frozenset({secret.label for secret in (*_CORE_FIXED, CORE_SLACK_USER_TOKEN)})

REGISTRY: tuple[SecretLabel, ...] = (
    GITLAB_BOT,
    GITLAB_BOT_ALIAS,
    GITHUB_BOT,
    GITHUB_APP_KEY,
    GITHUB_APP_WEBHOOK,
    GITHUB_HOOK_WEBHOOK,
    GITLAB_HOOK_WEBHOOK,
    SLACK_BOT,
    SLACK_APP,
    SLACK_CONNECT_CLIENT_ID,
    SLACK_CONNECT_CLIENT_SECRET,
    NOTION,
    SENTRY,
    OUTLOOK_TENANT_ID,
    OUTLOOK_CLIENT_ID,
    OUTLOOK_CLIENT_SECRET,
    GITLAB_USER_FALLBACK,
    GITLAB_ADMIN_POOL,
    SKILL_SOURCE_KEY,
    SKILL_SOURCE_KNOWN_HOSTS,
    GITLAB_SIGN_IN,
    GITHUB_SIGN_IN,
    CONTROL_DB_URL,
    DECISION_MODEL_KEY,
    DECISION_MODEL_ACCOUNT,
    DEV_DB_PASSWORD,
    E2E_LOGIN,
    GITLAB_USER_TOKENS,
    GITHUB_USER_TOKENS,
    GITLAB_APPROVAL_CONSENT,
    SLACK_USER_TOKENS,
    NOTION_USER_TOKENS,
    MICROSOFT_USER_TOKENS,
    CLAUDE_LOGIN,
    ANTHROPIC_API_KEY,
    *INSTANCE_MODEL_ACCOUNTS.values(),
    *_CORE_FIXED,
    CORE_SLACK_USER_TOKEN,
)


def secret_manager_references(store: SecretStore) -> dict[str, str]:
    return {secret.name_on(store): secret.ids.on(store) for secret in REGISTRY if secret.store is Store.REFERENCE}


def secret_ids(store: SecretStore) -> frozenset[str]:
    return frozenset(secret_id for secret in REGISTRY if (secret_id := secret.ids.on(store)))


def find(name: str) -> SecretLabel | None:
    return next((secret for secret in REGISTRY if secret.covers(name)), None)


def cluster_id(name: str) -> str | None:
    """The cluster container *name* is read from; a person's is named by the name's first placeholder."""
    secret = find(name)
    if secret is None or not secret.ids.cluster:
        return None
    person = secret.person(name)
    return secret.ids.cluster if person is None else user_secret_id(*person)


def cluster_id_of(host_id: str) -> str:
    return next((secret.ids.cluster for secret in REGISTRY if secret.ids.host == host_id), "")


def belongs_on(scope: Scope, *, deployed: bool) -> bool:
    """Whether a secret of *scope* is kept on this machine; a deployed venue is one that mounts its secrets."""
    if scope is Scope.DEPLOYED_VENUE:
        return deployed
    return not (scope is Scope.WORKSTATION and deployed)


def kept_elsewhere(name: str, *, deployed: bool) -> bool:
    """Whether the registry keeps *name* on another kind of machine; an unregistered name is kept everywhere."""
    secret = find(name)
    return secret is not None and not belongs_on(secret.scope, deployed=deployed)


def cluster_ids_file() -> str:
    platform = {name for name in secret_ids(SecretStore.CLUSTER) if PLATFORM_ID.fullmatch(name)}
    return "".join(f"{secret_id}\n" for secret_id in sorted(platform | USER_PATTERNS))


if __name__ == "__main__":
    sys.stdout.write(f"{DEPLOYED_SLACK_REF}\n" if "--slack-token-ref" in sys.argv[1:] else cluster_ids_file())
