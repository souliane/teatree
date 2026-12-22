"""Whether one simple command keeps secret scanning from running: the one rule every screen that keeps scanning on uses.

The command is read after quote removal, so a setting the shell assembles from quoted pieces is its resolved name. A
hook runner told to uninstall, and a git call that skips its hooks by flag, points git at other hooks, another
repository or another program directory, defines an alias or an include, or writes a commit object without its hooks.
A ``git config`` read is served.
"""

from collections.abc import Sequence
from pathlib import PurePath

from teatree.hooks.git_bypass_detect import HOOKS_PATH_NAME, sets_git_config_env
from teatree.utils.git_containment.argv import is_git, names_no_verify, verb_index
from teatree.utils.git_containment.plain_words import config_reads
from teatree.utils.prek_config import PREK_CONFIG_NAMES

#: The files that decide what secret scanning checks: the hook runners' configurations and the scanner's own.
SCANNING_CONFIG = frozenset({*PREK_CONFIG_NAMES, ".gitleaks.toml", "gitleaks.toml", ".gitleaksignore"})
HOOK_PROGRAMS = frozenset({"prek", "pre-commit"})
_UNINSTALL = "uninstall"
_HOOK_KEYS = frozenset({"include.path", "init.templatedir"})
_HOOK_KEY_PREFIXES = ("alias.", "includeif.")
_OTHER_REPOSITORY = "--git-dir"
_OTHER_PROGRAMS = "--exec-path"
_SETTING_OPTIONS = frozenset({"-c", "--config-env"})
_CONFIG_VERB = "config"
_NEW_REPOSITORY_VERBS = frozenset({"clone", "init"})
_TEMPLATE = "--template"
#: The shortest prefix git reads as ``--template`` for a clone or an init.
_TEMPLATE_PREFIX = "--te"
_SHORT_SETTING = "-c"
_CONFIG_OPTION = "--config"
#: Writes a commit object with no hook run at all.
_HOOKLESS_COMMIT = "commit-tree"


def _redirects_hooks(key: str) -> bool:
    name = key.casefold()
    return HOOKS_PATH_NAME in name or name in _HOOK_KEYS or name.startswith(_HOOK_KEY_PREFIXES)


def _global_options_redirect(options: Sequence[str]) -> bool:
    words = iter(options)
    for word in words:
        name, equals, attached = word.partition("=")
        if name.startswith(_OTHER_REPOSITORY) or (name.startswith(_OTHER_PROGRAMS) and equals):
            return True
        if name in _SETTING_OPTIONS and _redirects_hooks((attached or next(words, "")).partition("=")[0]):
            return True
    return False


def _new_repository_takes_other_hooks(words: Sequence[str]) -> bool:
    """A clone or an init given a hook setting, or a template to copy its hooks from."""
    for position, word in enumerate(words):
        name, equals, attached = word.partition("=")
        if len(name) >= len(_TEMPLATE_PREFIX) and _TEMPLATE.startswith(name):
            return True
        following = words[position + 1] if position + 1 < len(words) else ""
        setting = attached if equals else following
        sets = name == _SHORT_SETTING or (len(name) > len("--") and _CONFIG_OPTION.startswith(name))
        if sets and _redirects_hooks(setting.partition("=")[0]):
            return True
    return False


def _config_names_hooks(words: Sequence[str]) -> bool:
    return not config_reads(words) and any(_redirects_hooks(word) for word in words)


def _skips_git_hooks(argv: Sequence[str]) -> bool:
    index = verb_index(argv)
    if _global_options_redirect(argv[1:index]):
        return True
    if index is None:
        return False
    verb = argv[index]
    return (
        verb == _HOOKLESS_COMMIT
        or (verb == _CONFIG_VERB and _config_names_hooks(argv[index + 1 :]))
        or (verb in _NEW_REPOSITORY_VERBS and _new_repository_takes_other_hooks(argv[index + 1 :]))
        or names_no_verify(argv)
    )


def switches_scanning_off(argv: Sequence[str], assignments: Sequence[str] = ()) -> bool:
    """Whether *argv*, with the *assignments* the shell sets for it, keeps secret scanning from running."""
    if any(sets_git_config_env(word) for word in assignments):
        return True
    if argv and PurePath(argv[0]).name in HOOK_PROGRAMS:
        return _UNINSTALL in argv[1:]
    return is_git(argv) and _skips_git_hooks(argv)
