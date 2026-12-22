"""The secrets the writer reads from Secret Manager: their settings, and their default ids from the registry."""

from teatree.secret_store import secret_registry

GITLAB_BOT_NAME_SETTING = "FACTORY_GITLAB_SECRET"
DEFAULT_GITLAB_BOT_NAME = secret_registry.GITLAB_BOT.ids.host
SLACK_BOT_NAME = secret_registry.SLACK_BOT.ids.host
USER_FALLBACK_NAME_SETTING = "FACTORY_GITLAB_USER_FALLBACK_SECRET"
DEFAULT_USER_FALLBACK_NAME = secret_registry.GITLAB_USER_FALLBACK.ids.host
OWNER_POOL_NAME_SETTING = "FACTORY_GITLAB_OWNER_POOL_SECRET"
DEFAULT_OWNER_POOL_NAME = secret_registry.GITLAB_ADMIN_POOL.ids.host
