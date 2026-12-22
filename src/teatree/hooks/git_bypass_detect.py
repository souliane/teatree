"""Detect a git command that silences hooks, redirects what they read, or schedules an out-of-band auto-merge.

The one home of the safety-critical denylist that ``hooks/scripts/direct_command_guard``
and Lane B (the ``pydantic_ai`` shell) both refuse on: a command that
disables the git verification hooks (``--no-verify``, the ``git -c
core.hooksPath=…`` silencer, ``git config core.hooksPath``, ``SKIP=<hook id>``),
redirects git's configuration (``GIT_CONFIG_*``, ``HOME``, ``XDG_CONFIG_HOME``) or the
config store the gates read (``FACTORY_CONTROL_DB_URL``, ``FACTORY_SECRET_DIR``,
``T3_DATA_DIR``, ``XDG_DATA_HOME``) on a command that commits, pushes or runs prek,
writes a remote-tracking ref (``refs/remotes/…``) by hand so a tool believes the
remote holds commits it does not, skips commit signing (``--no-gpg-sign``), or
schedules a GitLab pipeline-succeeds auto-merge (``git push -o
merge_request.merge_when_pipeline_succeeds`` or ``merge_request.auto_merge``) — each a way to land work past the
gates the keystone merge enforces. The full direct-command denylist (docker,
npm, pip, playbook workflow bypasses) is a workflow-convention gate that stays
in the PreToolUse guard; only this hook/merge-bypass family is a hard-deny the
headless shell shares.

Pure and self-contained (stdlib-only) so it is importable by Lane B AND by the
cold PreToolUse subprocess. VALUE/CONFIG patterns (``core.hooksPath=``, the
push-option value) are scanned against the RAW command so quoting cannot evade
them; the flag patterns (``--no-verify`` / ``--no-gpg-sign``) are scanned against
a quote-stripped copy so the phrase inside a commit message / grep argument does
not false-fire — the exact split
:func:`hooks.scripts.direct_command_guard.deny_match` uses, so the
:mod:`teatree.hooks.hard_deny_registry` deny-corpus parity test binds the two.
"""

import re

_HOOKS_PATH_REASON = (
    "BLOCKED: `git -c core.hooksPath=…` bypasses git hooks (equivalent to `--no-verify`) — "
    "fix the hook failure instead."
)
_AUTO_MERGE_REASON = (
    "BLOCKED: `git push -o merge_request.merge_when_pipeline_succeeds` (or `merge_request.auto_merge`) schedules an "
    "auto-merge "
    "bypassing the FSM keystone — use `t3 <overlay> ticket merge` instead."
)
_NO_VERIFY_REASON = "BLOCKED: `--no-verify` — fix the hook failure instead of bypassing it."
_NO_GPG_REASON = "BLOCKED: `--no-gpg-sign` — do not bypass signing without explicit user approval."
_SKIP_REASON = (
    "BLOCKED: `SKIP=<hook id>` on a command that commits, pushes or runs prek switches that hook off "
    "(equivalent to `--no-verify`) — fix the hook failure instead."
)
_GIT_CONFIG_ENV_REASON = (
    "BLOCKED: `GIT_CONFIG_*=`, `HOME=` or `XDG_CONFIG_HOME=` on a command that commits, pushes or runs prek "
    "redirects git's configuration, its hooks directory included (equivalent to `--no-verify`) — "
    "fix the hook failure instead."
)
_STORE_REDIRECT_REASON = (
    "BLOCKED: `FACTORY_CONTROL_DB_URL=`, `FACTORY_SECRET_DIR=`, `T3_CONFIG_DB=`, `T3_DATA_DIR=` or "
    "`XDG_DATA_HOME=` on a command that "
    "commits, pushes or runs prek aims the gates at a config store of the caller's choosing "
    "(equivalent to `--no-verify`) — the gate reads the owner's own store."
)
_PLANTED_REF_REASON = (
    "BLOCKED: writing a remote-tracking ref (`refs/remotes/…`) by hand makes every tool that reads one "
    "believe the remote already has commits it does not — `git fetch` the remote instead."
)
_HOOKS_PATH_CONFIG_REASON = (
    "BLOCKED: `git config core.hooksPath …` redirects git's hooks directory "
    "(equivalent to `--no-verify`) — fix the hook failure instead."
)

# ``git`` accepts its own global options between the program word and the
# subcommand (``git -c push.default=simple push``, ``git -C <dir> push``,
# ``git --no-pager push``), so a contiguous ``git push`` match misses a real
# bypass written in any of those shapes. Each option is optionally followed by a
# separate value token; the trailing group backtracks so a value-less option
# (``--no-pager``) does not swallow ``push``.
_GIT_GLOBAL_OPTS: str = r"(?:-{1,2}\S+(?:\s+[^-\s]\S*)?\s+)*"

# git accepts four spellings of one push option — ``-o V``, ``-oV``,
# ``--push-option V`` and ``--push-option=V`` (verified against git 2.50.1) — and
# all four schedule the identical auto-merge.
_AUTO_MERGE_PUSH_OPTION: str = (
    r"(?:-o|--push-option)[\s=]*['\"]?merge_request\.(?:merge_when_pipeline_succeeds|auto_merge)"
)

# What a hook is attached to: a commit, a push, prek running the hooks, or a ``t3`` verb that pushes for the caller.
_HOOKED_RUN: str = (
    rf"(?:\bgit\s+{_GIT_GLOBAL_OPTS}(?:commit|push)\b"
    r"|(?<![\w./-])(?:prek|pre-commit)(?=\s|$)"
    r"|(?<![\w./-])t3\s+(?:[\w-]+\s+){0,2}?(?:push|fast-push|ship|handover|salvage|ensure-pr|pr\s+create)\b)"
)

# Environment names that point git's configuration, or the config store the gates read, elsewhere.
_GIT_CONFIG_ENV: str = r"GIT_CONFIG_(?:COUNT|KEY_\w+|VALUE_\w+|GLOBAL|SYSTEM|NOSYSTEM|PARAMETERS)"
_GIT_CONFIG_REDIRECTS: str = rf"{_GIT_CONFIG_ENV}|HOME|XDG_CONFIG_HOME"
_STORE_REDIRECTS: str = r"FACTORY_CONTROL_DB_URL|FACTORY_SECRET_DIR|T3_CONFIG_DB|T3_DATA_DIR|XDG_DATA_HOME"

# Writing a remote-tracking ref (never deleting one): ``update-ref``, a two-operand ``symbolic-ref`` (one
# operand only reads it), a refspec onto one, or a shell write into the refs directory.
_SYMREF_WORD: str = r"[^\s;&|<>-][^\s;&|<>]*(?=\s|$|[;&|])"
_PLANTED_REF: str = (
    r"\bgit\b[^\n;&|]*\bupdate-ref\b(?![^\n;&|]*\s(?:-d|--delete)\b)[^\n;&|]*\brefs/remotes/"
    r"|\bgit\b[^\n;&|]*\bsymbolic-ref\b(?![^\n;&|]*\s(?:-d|--delete)\b)(?:\s+-[^\s;&|]+)*\s+"
    rf"(?:{_SYMREF_WORD}\s+(?:-[^\s;&|]+\s+)*refs/remotes/|refs/remotes/[^\s;&|]*\s+(?:-[^\s;&|]+\s+)*{_SYMREF_WORD})"
    r"|\bgit\b[^\n;&|]*\b(?:fetch|pull|push)\b[^\n;&|]*:\+?refs/remotes/"
    r"|(?:>>?|\btee\b|\bcp\b|\bmv\b|\bln\b)[^\n;&|]*\brefs/remotes/"
)

# VALUE/CONFIG patterns — scanned against the RAW command (quoting cannot evade).
VALUE_BYPASSES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bgit\b.*-c\s+['\"]?core\.hooksPath\s*=", re.IGNORECASE), _HOOKS_PATH_REASON),
    (re.compile(r"\bgit\b.*\bconfig\b.*\bcore\.hooksPath[ \t]+[^\s;&|]", re.IGNORECASE), _HOOKS_PATH_CONFIG_REASON),
    (re.compile(rf"\bgit\s+{_GIT_GLOBAL_OPTS}push\b.*{_AUTO_MERGE_PUSH_OPTION}"), _AUTO_MERGE_REASON),
)

# Redirects of what the gates themselves read, scanned RAW too. A command that leads with ``t3`` or a read-only
# program carries them just as well, so no leader allowlist may wave one through.
REDIRECT_BYPASSES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"(?s)(?<!\w)(?:{_GIT_CONFIG_REDIRECTS})=.*?{_HOOKED_RUN}"), _GIT_CONFIG_ENV_REASON),
    (re.compile(rf"(?s)(?<!\w)(?:{_STORE_REDIRECTS})=.*?{_HOOKED_RUN}"), _STORE_REDIRECT_REASON),
    (re.compile(rf"(?s)(?<!\w)SKIP=.*?{_HOOKED_RUN}"), _SKIP_REASON),
    (re.compile(_PLANTED_REF), _PLANTED_REF_REASON),
)

# TOOL-INVOCATION flag patterns — scanned against a quote-stripped copy so a flag
# mentioned inside a commit message / grep argument does not false-block.
FLAG_BYPASSES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bgit\s+\S+.*--no-verify\b"), _NO_VERIFY_REASON),
    (re.compile(r"\bgit\s+\S+.*--no-gpg-sign\b"), _NO_GPG_REASON),
)

HOOK_SILENCING_REASONS = frozenset(
    {_HOOKS_PATH_REASON, _HOOKS_PATH_CONFIG_REASON, _GIT_CONFIG_ENV_REASON, _SKIP_REASON, _NO_VERIFY_REASON}
)

_QUOTED_LITERAL_RE = re.compile(r"'[^']*'|\"[^\"]*\"")


#: git's hooks path setting, case folded as git reads it.
HOOKS_PATH_NAME = "hookspath"
_SETS_GIT_CONFIG_ENV = re.compile(
    rf"(?<![\w$])(?:{_GIT_CONFIG_ENV}|GIT_DIR|GIT_COMMON_DIR|GIT_TEMPLATE_DIR|GIT_EXEC_PATH)="
)
#: The one form that may name the hooks path: a lone plain ``git config`` read, single spaces, nothing chained.
_PLAIN_HOOKS_PATH_READ = re.compile(
    r"git config (?:--get|--get-all|--get-regexp|--list|-l|get|list)(?: [\w./-]+)*", re.IGNORECASE
)
_CHAINS_OR_SUBSTITUTES = frozenset("\n\r;&|`$()<>")


def sets_git_config_env(command: str) -> bool:
    """Whether *command* sets git's configuration, repository or program directory by environment, even exported."""
    return _SETS_GIT_CONFIG_ENV.search(command) is not None


def names_hooks_path(command: str) -> bool:
    """Whether *command* names git's hooks path anywhere in its raw text, except in a lone plain ``git config`` read.

    A wrapper, a ``sh -c`` payload or an unknown git option cannot hide the name here; a name the shell assembles from
    quoted pieces is read on the words after quote removal, by :mod:`teatree.hooks.scanning_off`.
    """
    if HOOKS_PATH_NAME not in command.casefold():
        return False
    lone = not _CHAINS_OR_SUBSTITUTES & set(command)
    return not (lone and _PLAIN_HOOKS_PATH_READ.fullmatch(command.strip(" ")) is not None)


def git_bypass_deny_reason(command: str) -> str | None:
    """Return the deny reason for a hook/merge-bypass git command, or ``None``.

    ``None`` for anything that does not silence hooks (the flag, the hooks-directory
    setting or ``SKIP=``), redirect git's configuration or the term registry on a command
    that commits, pushes or runs prek, plant a remote-tracking ref by hand, skip signing,
    or schedule an auto-merge — including ordinary git ops and prose that merely mentions
    a flag inside a quoted argument.
    """
    if not command:
        return None
    for pattern, reason in (*VALUE_BYPASSES, *REDIRECT_BYPASSES):
        if pattern.search(command):
            return reason
    quote_stripped = _QUOTED_LITERAL_RE.sub(" ", command)
    for pattern, reason in FLAG_BYPASSES:
        if pattern.search(quote_stripped):
            return reason
    return None


__all__ = [
    "FLAG_BYPASSES",
    "HOOKS_PATH_NAME",
    "HOOK_SILENCING_REASONS",
    "REDIRECT_BYPASSES",
    "VALUE_BYPASSES",
    "git_bypass_deny_reason",
    "names_hooks_path",
    "sets_git_config_env",
]
