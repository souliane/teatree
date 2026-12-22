"""What the factory manifests give every role that runs git, for a test that starts such a role."""

HOOKS_DIR = "/usr/local/share/factory-git-guard/hooks"


def guard_environment(hooks: str = HOOKS_DIR) -> dict[str, str]:
    return {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "core.hooksPath",
        "GIT_CONFIG_VALUE_1": hooks,
        "DJANGO_SETTINGS_MODULE": "teatree.settings",
    }
