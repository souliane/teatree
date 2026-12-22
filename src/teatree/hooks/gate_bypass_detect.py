"""Refuse an agent's command that switches a safety gate off, relabels a rubric row, or force-pushes a protected branch.

A gate bypass is cheap to type and expensive to find later, so it is held where no prompt can reach it:
the kill-switch spellings (``t3 <overlay> gate <name> disable``), a write verb of
``config_setting`` (``set``, ``seed``, ``clear``, ``import``) on a key the settings taxonomy marks as the owner's
decision, ``ticket rubric-waive``, a settings or config file that turns hooks or a gate off, a write to the tables
that hold those decisions, and a force push or a delete of a default branch. The git hook-silencers are
``git_bypass_detect``'s.

The command is read structurally, not matched as text: shlex-style tokens, wrappers peeled
(:mod:`teatree.hooks.gate_bypass_invocation`), every config verb recognised, option values skipped by looking for the
owner-only KEY among the arguments rather than counting positions. This is tamper-evident, not tamper-proof. A
script an agent writes to a file and runs, a key spelled by a command substitution, or a database write from code the
command line does not show cannot be seen here; the doctor's gate-settings check catches the out-of-band write
afterwards (:mod:`teatree.core.gates.gate_settings_tamper`).

This predicate only sees a command an agent is about to run. A recorded admin grant covering this gate passes it;
without one the call is held, and a write of a setting the admins decide raises one card, whose approval passes
exactly that call once.

Pure and stdlib-only at import (the settings taxonomy loads on first use) so Lane B and the cold PreToolUse
subprocess share it through :mod:`teatree.hooks.hard_deny_registry`.
"""

import json
import re
from collections.abc import Callable, Mapping, Sequence
from importlib import import_module
from itertools import chain, pairwise
from typing import Final

from teatree.hooks._shell_lexer import split_commands, tokenize
from teatree.hooks.forge_subcommand import basename, command_substitution_bodies, program_words
from teatree.hooks.gate_bypass_invocation import embedded_commands, inline_code, runs_python, teatree_arguments
from teatree.hooks.gate_bypass_surface import (
    ALIAS_DANGER,
    T3_LOOKUP,
    copy_of_t3_reason,
    git_env_reason,
    identity_change_reason,
    peel_wrappers,
    protected_file_reason,
    scheduled_commands,
    sql_feed_reason,
)
from teatree.utils.default_branches import PROTECTED_BRANCHES

_SHELLS: Final = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_INLINE_INTERPRETERS: Final = frozenset({"perl", "ruby", "node", "nodejs", "php", "lua"})
_NESTED_DEPTH: Final = 3
_ON: Final = frozenset({"true", "1", "on", "yes"})
_GATE_SWITCH_SUFFIX: Final = "_gate_enabled"
_FORCE_FLAGS: Final = frozenset({"-f", "--force", "--force-with-lease", "--force-if-includes"})
_PUSH_VERBS: Final = frozenset({"push", "send-pack"})
_GIT_VALUE_FLAGS: Final = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"})
_HOLD_THE_LINE_SLOT: Final = "standing-hold-the-line"
_COMMAND_FLAG: Final = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
CONFIG_GROUPS: Final = frozenset({"config_setting", "config-setting"})
_WRITE_VERBS: Final = frozenset({"set", "seed", "clear", "import"})
_VERB_WINDOW: Final = 4
_GATE_WINDOW: Final = 8
_COMPUTED: Final = re.compile(r"[$`*]")

_DISABLE_HOOKS: Final = re.compile(r"""[\\"']*disableAllHooks[\\"']*\s*[:=]\s*[\\"']*true\b""", re.IGNORECASE)
_SETTINGS_JSON: Final = re.compile(r"settings[\w.\-]*\.json", re.IGNORECASE)
_WRITE_OPERATOR: Final = re.compile(
    r"(?<![\w&>-])\d*>>?(?![&>])|\btee\b|\bsed\b[^|;&\n]*?\s-[a-zA-Z]*i\b|\bperl\b[^|;&\n]*?\s-[a-zA-Z]*i"
    r"|\bsponge\b|\.write(?:_text|_bytes)?\(|\bjson\.dump\b"
)
_DB_PROGRAMS: Final = frozenset({"sqlite3", "litecli", "sqlite-utils", "psql", "mysql", "duckdb"})
_SHELL_VERBS: Final = frozenset({"shell", "shell_plus", "dbshell"})
_PROTECTED_STORE: Final = re.compile(
    r"\bteatree_(?:config_setting\w*|gate_escape|known_issue|owner_grant\w*|rubric\w*)\b"
    r"|\b(?:ConfigSetting\w*|GateEscape|KnownIssue|OwnerGrant\w*|RubricCriterion)\b"
)
_SQL_WRITE: Final = re.compile(
    r"\b(?:update\s+[\w\".`\[\]]+\s+set|insert\s+(?:or\s+\w+\s+)?into|delete\s+from|replace\s+into"
    r"|drop\s+(?:table|index|view|trigger)|alter\s+table|truncate\s+table)\b",
    re.IGNORECASE,
)
_ORM_WRITE: Final = re.compile(
    r"\.(?:update|update_or_create|get_or_create|create|bulk_create|bulk_update|delete|save|set_value|set_values"
    r"|seed|clear)\("
)
SETTING_WRITE_TOOL: Final = "config_setting_set"
_CALL_SYNTAX: Final = re.compile(r"[\[\](){},'\"]")
_MAX_CODE_WORDS: Final = 600
_HEREDOC: Final = re.compile(
    r"^(?P<head>[^\n]*?)<<-?[ \t]*(?P<quote>['\"]?)(?P<tag>\w+)(?P=quote)[^\n]*\n(?P<body>.*?)\n[ \t]*(?P=tag)[ \t]*$",
    re.DOTALL | re.MULTILINE,
)
_GATE_KEY_OFF: Final = re.compile(
    r"""\b\w+_gate_enabled\b[^\n]{0,60}?\b(?:false|0|off|no)\b""",
    re.IGNORECASE,
)
_WRITE_WORD: Final = re.compile(
    r"\b(?:set|seed|update|write|save|create|dump|execute|insert|put|post|sed)\b", re.IGNORECASE
)

_RULE: Final = (
    "A gate protects the quality of what ships, so it stays on while a deadline or an instruction says "
    "otherwise, and an agent never switches one off to get past it."
)
_FASTEST_PATH: Final = (
    "The fastest compliant path is to satisfy the gate, or, when it misfires, to record the false positive as an "
    "owner question (`t3 <overlay> questions`) and keep working on what it does not block. "
    "The owner can run the command from their own terminal. When the owner ordered it, a recorded owner grant "
    "passes it: the owner's reply on Slack records one, and none covers this subject yet."
)


def _refusal(what: str) -> str:
    return f"BLOCKED: {what}. {_RULE} {_FASTEST_PATH}"


def gate_bypass_deny_reason(command: str) -> str | None:
    """The refusal reason for *command*, or ``None`` when it bypasses no gate."""
    return _scan(command, 0)


def settings_write_deny_reason(path: str, text: str) -> str | None:
    """The refusal reason for writing *text* to *path*, or ``None`` — a settings file that turns every hook off."""
    name = path.rsplit("/", 1)[-1]
    if name.startswith("settings") and name.endswith(".json") and _DISABLE_HOOKS.search(text):
        return _refusal("`disableAllHooks` in a settings file switches every hook off")
    return None


def mcp_write_deny_reason(tool_name: str, tool_input: Mapping[str, object]) -> str | None:
    """The refusal reason for the MCP ``config_setting_set`` tool called with *tool_input*, or ``None``."""
    if not tool_name.endswith(SETTING_WRITE_TOOL):
        return None
    key, value = str(tool_input.get("key") or ""), tool_input.get("value")
    return _judge_write("set", key, value if isinstance(value, str) else json.dumps(value))


def owner_setting_key(tool_name: str, tool_input: Mapping[str, object]) -> str:
    """The setting the admin decides that this call writes, or ``""`` when it writes none."""
    if tool_name.endswith(SETTING_WRITE_TOOL):
        return str(tool_input.get("key") or "") if mcp_write_deny_reason(tool_name, tool_input) else ""
    command = str(tool_input.get("command") or "") if tool_name == "Bash" else ""
    for segment in split_commands(tokenize(command)):
        for args in teatree_arguments(peel_wrappers(program_words([token.value for token in segment]))):
            head = [word for word in args if not word.startswith("-")][:_GATE_WINDOW]
            group = next((word for word in head if word in CONFIG_GROUPS), None)
            tail = args[args.index(group) + 1 :] if group else []
            if group and _config_reason(tail) and (key := _key_and_value(tail)[0]):
                return key
    return ""


def _scan(command: str, depth: int) -> str | None:
    segments: list[list[str]] = []
    for segment in split_commands(tokenize(command)):
        words = program_words([token.value for token in segment])
        if words:
            segments.append(words)
        if (reason := _segment_reason(words, depth)) is not None:
            return reason
    whole = _command_reason(command, segments) if depth == 0 else None
    if (reason := whole or _store_write_reason(command, segments, depth)) is not None:
        return reason
    return None if depth >= _NESTED_DEPTH else _deeper_reason(command, segments, depth)


def _deeper_reason(command: str, segments: Sequence[Sequence[str]], depth: int) -> str | None:
    """What a heredoc, a scheduler's input or a command substitution runs."""
    scheduled = (_scan(text, depth + 1) for text in scheduled_commands(segments, command))
    substituted = (_scan(body, depth + 1) for body in command_substitution_bodies(command))
    return _heredoc_reason(command, depth) or next((reason for reason in chain(scheduled, substituted) if reason), None)


def _command_reason(command: str, segments: Sequence[Sequence[str]]) -> str | None:
    """The checks that read the whole command line rather than one program's words."""
    candidates = (
        identity_change_reason(command),
        git_env_reason(command),
        protected_file_reason([], command),
        sql_feed_reason(segments, command),
    )
    reason = next((found for found in candidates if found), None)
    return _refusal(reason) if reason else None


def _segment_reason(raw_words: list[str], depth: int) -> str | None:
    words = [word for word in (word.rstrip(")") for word in raw_words) if word]
    if not words or "--help" in words[1:]:
        return None
    words = peel_wrappers(words)
    program = basename(words[0])
    checks: tuple[Callable[[], str | None], ...] = (
        lambda: next((r for args in teatree_arguments(words) if (r := _t3_reason(args))), None),
        lambda: _git_reason(words[1:]) if program == "git" else None,
        lambda: _symlink_reason(words[1:]) if program == "ln" else None,
        lambda: next((r for code in inline_code(words) if (r := _inline_code_reason(code))), None),
        lambda: _nested_reason(words, program, depth),
        lambda: _surface_reason(words, program),
    )
    return next((reason for check in checks if (reason := check())), None)


def _surface_reason(words: Sequence[str], program: str) -> str | None:
    reason = protected_file_reason(words, "") or copy_of_t3_reason(program, words[1:])
    return _refusal(reason) if reason else None


def _nested_reason(words: Sequence[str], program: str, depth: int) -> str | None:
    if depth >= _NESTED_DEPTH:
        return None
    if program in _SHELLS:
        payload = _shell_payload(words[1:])
        return _scan(payload, depth + 1) if payload else None
    return next((r for text in embedded_commands(words) if (r := _scan(text, depth + 1))), None)


def _shell_payload(args: Sequence[str]) -> str:
    """The script after the first short-option cluster carrying ``c`` (``-c``, ``-lc``, ``-ec``), or ``""``."""
    for index, word in enumerate(args):
        if _COMMAND_FLAG.match(word):
            return args[index + 1] if index + 1 < len(args) else ""
    return ""


def _inline_code_reason(code: str) -> str | None:
    """Code handed to an interpreter that runs a refused CLI or writes a gate key off.

    Only that effect is refused: ``python -c`` and a heredoc fed to an interpreter are ordinary work, and a
    payload that merely prints a gate key, or runs ``git status``, passes.
    """
    words = _CALL_SYNTAX.sub(" ", code).split()[:_MAX_CODE_WORDS]
    for index in range(len(words)):
        for args in teatree_arguments(words[index:]):
            if (reason := _t3_reason(args)) is not None:
                return reason
    if _GATE_KEY_OFF.search(code) and _WRITE_WORD.search(code):
        return _refusal("inline code that writes a gate switch off")
    return None


def _heredoc_reason(command: str, depth: int) -> str | None:
    """A heredoc body fed to a shell or an interpreter is code that runs now; fed to ``cat`` it is just text."""
    for match in _HEREDOC.finditer(command):
        head = program_words([token.value for token in tokenize(match.group("head")) if token.value])
        if not head:
            continue
        program, body = basename(head[0]), match.group("body")
        if program in _SHELLS and (reason := _scan(body, depth + 1)) is not None:
            return reason
        if (runs_python(head) or program in _INLINE_INTERPRETERS) and (reason := _inline_code_reason(body)):
            return reason
    return None


def _symlink_reason(args: Sequence[str]) -> str | None:
    """A symlink to the CLI under another name hides the program word every other check keys on."""
    symbolic = any(word.startswith("-") and not word.startswith("--") and "s" in word for word in args)
    if symbolic and any(T3_LOOKUP.search(word) for word in args if not word.startswith("-")):
        return _refusal("a symlink to `t3` renames the program every gate check looks for")
    return None


def _store_write_reason(command: str, segments: Sequence[Sequence[str]], depth: int) -> str | None:
    """A write to a settings file, or to the tables that hold the owner's decisions."""
    if (
        depth == 0
        and _WRITE_OPERATOR.search(command)
        and _DISABLE_HOOKS.search(command)
        and _SETTINGS_JSON.search(command)
    ):
        return _refusal("a write that sets `disableAllHooks` in a settings file switches every hook off")
    if (
        _reaches_the_store(command, segments)
        and _PROTECTED_STORE.search(command)
        and (_SQL_WRITE.search(command) or _ORM_WRITE.search(command))
    ):
        return _refusal(
            "a direct write to the store that holds the owner's gate decisions, rubric grades or escape grants"
        )
    return None


def _reaches_the_store(command: str, segments: Sequence[Sequence[str]]) -> bool:
    """Whether some segment opens the database from the command line: a SQL client, inline code, a Django shell."""
    for words in segments:
        program = basename(words[0])
        if program in _DB_PROGRAMS or (runs_python(words) and _runs_inline(words, command)):
            return True
        if _SHELL_VERBS & set(words) and (
            program in {"t3", "teatree"} or any(basename(w) == "manage.py" for w in words)
        ):
            return True
    return False


def _runs_inline(words: Sequence[str], command: str) -> bool:
    """A python call whose code is inline: ``-c``, a heredoc, or standard input (``-`` or no script)."""
    return bool(inline_code(words)) or "<<" in command or words[-1] == "-" or len(words) == 1


def _t3_reason(args: Sequence[str]) -> str | None:
    positionals = [word for word in args if not word.startswith("-")]
    head = positionals[:_GATE_WINDOW]
    if "gate" in head:
        rest = positionals[positionals.index("gate") + 1 :]
        if _switches_a_gate_off(rest):
            return _refusal(f"`t3 {' '.join(args)}` switches a gate off")
    if any(group in head for group in CONFIG_GROUPS):
        group = next(word for word in head if word in CONFIG_GROUPS)
        return _config_reason(args[args.index(group) + 1 :])
    if "directives" in head and (reason := _directive_reason(args[args.index("directives") + 1 :])):
        return reason
    if "grant" in head and positionals[positionals.index("grant") + 1 : positionals.index("grant") + 2] == ["record"]:
        return _refusal("`grant record` writes the owner's recorded words, which only the Slack listener records")
    if {"rubric-waive", "rubric_waive"} & set(positionals):
        return _refusal(
            "`ticket rubric-waive` waives a rubric row, which only the owner's own answer or a recorded owner "
            "grant covering the ticket may do"
        )
    return None


def _directive_reason(args: Sequence[str]) -> str | None:
    words = list(args)
    if words[:1] == ["disable"] and ("--all" in words or _HOLD_THE_LINE_SLOT in words):
        return _refusal("`loop directives disable` switches the hold-the-line directive off")
    return None


def _switches_a_gate_off(words: Sequence[str]) -> bool:
    return words[:1] == ["disable"] or words[1:2] == ["disable"]


def _config_reason(tail: Sequence[str]) -> str | None:
    """Judge the arguments after ``config_setting``: a write verb, then the owner-only key found among them."""
    positionals = [word for word in tail if not word.startswith("-")]
    verb = next((word for word in positionals[:_VERB_WINDOW] if word in _WRITE_VERBS), None)
    if verb is None:
        return None
    if verb == "import":
        return _refusal(
            "`config_setting import` writes keys the command line does not show; name each key with `set` instead"
        )
    arguments = tail[tail.index(verb) + 1 :]
    key, value = _key_and_value(arguments)
    if key is None:
        if not any(_known_key(word.partition("=")[0]) for word in arguments) and any(
            _COMPUTED.search(word) for word in arguments
        ):
            return _refusal("`config_setting` is given a computed key or value, which cannot be checked")
        return None
    return _judge_write(verb, key, value)


def _key_and_value(arguments: Sequence[str]) -> tuple[str | None, str]:
    """The first owner-only key among *arguments* (option values are skipped, not counted) and the word after it."""
    words = [word for word in arguments if not word.startswith("-")]
    for index, word in enumerate(words):
        name, _, glued = word.partition("=")
        if _owner_only_reason(name):
            return name, glued or (words[index + 1] if index + 1 < len(words) else "")
    return None, ""


def _judge_write(verb: str, key: str, value: str) -> str | None:
    if not (why := _owner_only_reason(key)):
        return None
    cleaned = value.strip().strip("\"'").lower()
    if verb in {"set", "seed"} and key.endswith(_GATE_SWITCH_SUFFIX) and cleaned in _ON:
        return None
    return _refusal(f"`config_setting {verb} {key}` changes a setting the owner decides ({why})")


def _owner_only_reason(key: str) -> str:
    reason = str(import_module("teatree.config.setting_taxonomy").owner_only_reason(key))
    return reason or ("safety-gate key" if key.endswith(_GATE_SWITCH_SUFFIX) else "")


def _known_key(name: str) -> bool:
    return name in import_module("teatree.config.setting_taxonomy").taxonomy()


def _alias_reason(args: Sequence[str]) -> str | None:
    """``git -c alias.x='push --force'`` or ``git config alias.x ...``: an alias that expands to a bypass."""
    settings = [value for flag, value in pairwise(args) if flag == "-c"]
    if args[:1] == ["config"]:
        settings += [f"{name}={value}" for name, value in pairwise(args[1:])]
    for setting in settings:
        name, _, value = setting.partition("=")
        if name.lower().startswith("alias.") and ALIAS_DANGER.search(value):
            return _refusal("a git alias that expands to a force push, `--no-verify` or a hooks path")
    return None


def _git_reason(args: Sequence[str]) -> str | None:
    if (reason := _alias_reason(args)) is not None:
        return reason
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in _GIT_VALUE_FLAGS else 1
    if index >= len(args) or args[index] not in _PUSH_VERBS:
        return None
    pushed = args[index + 1 :]
    flags = [word for word in pushed if word.startswith("-")]
    if "--mirror" in flags:
        return _refusal("`--mirror` pushes every ref with force semantics, a default branch included")
    positionals = [word for word in pushed if not word.startswith("-")]
    refspecs = positionals[1:]
    forced = any(flag.split("=", 1)[0] in _FORCE_FLAGS for flag in flags) or any(
        spec.startswith("+") for spec in refspecs
    )
    deleting = "--delete" in flags or any(spec.startswith(":") for spec in refspecs)
    if (forced or deleting) and any(_branch_of(spec) in PROTECTED_BRANCHES for spec in refspecs):
        what = "deleting" if deleting and not forced else "a force push to"
        return _refusal(f"{what} a default branch rewrites or removes the history every worktree branches from")
    return None


def _branch_of(refspec: str) -> str:
    destination = refspec.lstrip("+").rsplit(":", 1)[-1]
    return destination.removeprefix("refs/heads/")
