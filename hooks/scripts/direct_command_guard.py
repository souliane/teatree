"""Deny a Bash command that bypasses the ``t3`` CLI.

Agents must drive workspace / server / database / test operations through the
``t3`` CLI, never the underlying tools (``manage.py runserver``, ``docker compose
up``, ``createdb``, ``playwright test``, ``pip install``, ``--no-verify``,
``PYTHONPATH=…src python3``, the
``git -c core.hooksPath=…`` hook-silencer, the ``git push -o
merge_request.merge_when_pipeline_succeeds`` auto-merge, …). This gate closes
those bypasses at the Bash boundary: a command matching the denylist is denied
with a message naming the sanctioned ``t3`` path; a legitimate ``t3`` invocation
or a read-only command that merely MENTIONS a blocked tool passes through.

Conservative by construction. ``deny_match`` honours a ``t3``/read-only prefix
allowlist (so ``grep 'manage.py' README`` is not blocked) but only when the
command has no shell-chaining operator (``grep x; pip install y`` chains a
blocked write past a read-only prefix and must be inspected whole). VALUE/CONFIG
patterns are scanned against the RAW command so quoting cannot evade them
(``git -c "core.hooksPath=/dev/null"``); TOOL-INVOCATION patterns are scanned
against a quote-stripped copy so a blocked tool name inside a commit message or
grep argument does not false-block. The ``T3_ALLOW_REMOTE_DUMP=1`` defunct bypass
is denied first, even before the allowlist.

The router runs :func:`handle_block_direct_commands` on every ``PreToolUse``;
:data:`BLOCKED_COMMANDS` is the combined denylist the BLUEPRINT, the ship skill and the
merge-execution prose cite. The deny routes through the shared ``emit_pretooluse_deny``
chokepoint, which applies the repeated-denial circuit breaker before
``gate_decision`` writes the deny. A narrow targeted-command
gate — it denies only specific ``t3``-CLI-bypass commands, never arbitrary Bash —
so it is on the never-lockout allowlist.

Cold-import safe: the live PreToolUse hook is a bare ``python3`` subprocess with
no guarantee of an installed environment, so the module top imports only stdlib and
:mod:`teatree.hooks.git_bypass_detect`, the stdlib-only home of the hook- and merge-bypass
patterns — never Django / ``teatree.core``.
"""

import re
import sys
from pathlib import Path, PurePosixPath

from hooks.scripts.pretooluse_deny import emit_pretooluse_deny

# Pure and stdlib-only, so a bare ``python3`` hook process can load it from the plugin's own tree.
if str(Path(__file__).resolve().parents[2] / "src") not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from teatree.hooks.git_bypass_detect import FLAG_BYPASSES, REDIRECT_BYPASSES, VALUE_BYPASSES

# Alias the bare and ``hooks.scripts.`` names, so a helper patched in a test is the one the router runs.
sys.modules.setdefault("direct_command_guard", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.direct_command_guard", sys.modules[__name__])

# The flag alone is not the offence — a browser RUN carrying it is. Requiring the
# verb in the same segment is what keeps authoring the rule possible: a test
# fixture, a doc line or a script body naming the flag is data, and a gate that
# cannot tell those apart from an invocation blocks the work that pins it.
_BROWSER_RUN_VERB_RE = re.compile(r"\b(?:playwright|cypress|e2e|visual-qa|chromium?|chrome)\b", re.IGNORECASE)
_HEADED_FLAG_RE = re.compile(r"(?:^|\s)(?:--headed(?=\s|$)|--headless[= ]+(?:false|0|no)(?=\s|$))", re.IGNORECASE)
_HEADED_BROWSER_DENY_REASON = (
    "BLOCKED: a headed browser. Every agent-driven browser run is headless — a window "
    "opening on the owner's desktop mid-session is not acceptable, and the flag also "
    "drops `CI=1`, so the run no longer matches what CI executes. Drop the flag; "
    "a visible browser is for a human watching a run on their own machine."
)

_REMOTE_DUMP_ENV_RE = re.compile(r"\bT3_ALLOW_REMOTE_DUMP\s*=\s*1\b")
_REMOTE_DUMP_DENY_REASON = (
    "BLOCKED: `T3_ALLOW_REMOTE_DUMP=1` is a removed, defunct bypass — "
    "setting it does nothing and signals an attempt to circumvent the safety gate. "
    "A fresh remote dump is available only via `t3 <overlay> db refresh --fresh-dump`, "
    "which requires an explicit interactive per-invocation human approval the agent "
    "cannot satisfy. Ask the user to run that command themselves."
)

# Commands that are legitimate t3 CLI invocations — never block these.
# `uv run t3 ...` is intentionally NOT whitelisted here: it is caught by the
# blocked-commands list below so agents switch to the globally-installed t3.
_T3_CMD_PREFIX_RE = re.compile(
    r"^(?:\w+=\S+\s+)*t3\s",
)

# Read-only commands that may mention infrastructure tools as arguments
# (e.g. grep for 'playwright', echo about manage.py) — never block these.
_READONLY_CMD_PREFIX_RE = re.compile(
    r"^(?:(?:echo|printf|cat|grep|rg|awk|sed|head|tail|less|wc|file)(?=\s|$)|#)",
)

# A source root of THIS tree on ``PYTHONPATH``: the ``src`` entry of a project
# (so it must sit right after the ``=`` or a ``:`` separator) or the vendored
# core's own ``src``. An unrelated path that merely carries the segment
# (``/usr/src/app``) is not one, and neither is a bare directory name inside it.
_REPO_SOURCE_ROOT = r"(?:(?<=[=:])src|vendor/teatree/src)(?![\w.-])"
# A hand-set ``PYTHONPATH`` is only the offence when a HOST interpreter is the
# very next thing it feeds — further env assignments may sit between, nothing
# else. That is what leaves ``PYTHONPATH=… uv run …`` and ``PYTHONPATH=… t3 …``
# alone: those already resolve the environment the assignment is trying to fake.
_HOST_PYTHON_ON_REPO_PATH_RE = re.compile(
    rf"\bPYTHONPATH=\S*{_REPO_SOURCE_ROOT}\S*(?:\s+\w+=\S+)*\s+(?:\S*/)?python(?:3(?:\.\d+)?)?\b"
)

# Patterns that match a TOOL INVOCATION that, in any real command, appears
# unquoted at command position.  These are scanned against a quote-stripped
# copy of the command so a tool name that merely appears inside a quoted
# commit message / grep argument does not false-block.
_QUOTE_STRIPPED_BLOCKED: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\.venv/bin/"),
        "BLOCKED: `.venv/bin/...` — use `uv run` instead so the resolved environment matches `pyproject.toml`.",
    ),
    (
        _HOST_PYTHON_ON_REPO_PATH_RE,
        (
            "BLOCKED: `PYTHONPATH=...src python3 ...` — hand-building an import path for a "
            "host interpreter runs this tree's code outside the environment `pyproject.toml` "
            "resolves, so the result says nothing about the real one. Run it through "
            "`t3 <overlay> run ...` (or the container) instead."
        ),
    ),
    (
        re.compile(r"manage\.py\s+runserver"),
        "BLOCKED: `manage.py runserver` — use `t3 <overlay> worktree start` instead.",
    ),
    (
        re.compile(r"manage\.py\s+migrate"),
        "BLOCKED: `manage.py migrate` — use `t3 <overlay> worktree provision` instead.",
    ),
    (
        re.compile(r"\bnx\s+serve\b"),
        "BLOCKED: `nx serve` — use `t3 <overlay> worktree start` instead.",
    ),
    (
        re.compile(r"\bdocker\s+compose\s+(?:up|start)\b"),
        "BLOCKED: `docker compose up/start` — use `t3 <overlay> worktree start` instead.",
    ),
    (
        re.compile(r"\b(?:createdb|dropdb)\b"),
        "BLOCKED: `createdb`/`dropdb` — use `t3 <overlay> db reset` instead.",
    ),
    (
        re.compile(r"\b(?:npx\s+)?playwright\s+test\b"),
        (
            "BLOCKED: `playwright test` — for a lane whose Playwright config lives in THIS checkout "
            "(a browserless unit/static-analysis lane: no stack, no tenant, no credentials) use "
            "`t3 <overlay> e2e in-tree [--test-path <spec>] [--config <cfg>]`; for a browser suite "
            "against a running stack use `t3 <overlay> e2e run`."
        ),
    ),
    (
        re.compile(r"\bnpm\s+run\b"),
        (
            "BLOCKED: `npm run` — use `t3 <overlay> run build-frontend` "
            "(rebuild dist) or `t3 <overlay> worktree start` (full stack) instead."
        ),
    ),
    (
        re.compile(r"\b(?:pipenv|pip)\s+install\b"),
        "BLOCKED: `pip/pipenv install` — use `t3 <overlay> worktree provision` instead.",
    ),
    (
        re.compile(r"\b(?:pg_restore|pg_dump)\b"),
        "BLOCKED: `pg_restore`/`pg_dump` — use `t3 <overlay> db refresh` instead.",
    ),
    (
        re.compile(r"\bdslr\s+(?:restore|import|snapshot|rename|export)\b"),
        (
            "BLOCKED: mutating `dslr` subcommand — use "
            "`t3 <overlay> db refresh --dslr-snapshot <name>` instead. "
            "Only `dslr list` and `dslr delete` are allowed."
        ),
    ),
    # NOTE: ``gh pr merge`` / ``glab mr merge`` are NOT static-blocked here.
    # A pure regex cannot tell a teatree-managed repo (must use the keystone
    # `t3 <overlay> ticket merge` transition) from a lightweight repo with no
    # ticket/overlay FSM (which had no way to merge at all — a permanent
    # lockout). The cwd-aware ``handle_block_out_of_band_merge`` gate enforces
    # this with a managed-repo carve-out instead.
    (
        re.compile(r"\bsafety\s+(?:check|scan)\b"),
        "BLOCKED: `safety` — use `pip-audit` instead (`uv audit` is preview-only).",
    ),
    (
        re.compile(r"\buv\s+run\s+(?:\S+\s+)*?t3(?:\s|$)"),
        ("BLOCKED: `uv run t3` — the factory image installs teatree; call `t3` directly."),
    ),
    *FLAG_BYPASSES,
]

# Keep the combined list for any existing code that references BLOCKED_COMMANDS
# directly (e.g. downstream tests that import it). Every partition is included
# so the union is identical to the original list.
BLOCKED_COMMANDS: list[tuple[re.Pattern[str], str]] = [
    *REDIRECT_BYPASSES,
    *VALUE_BYPASSES,
    *_QUOTE_STRIPPED_BLOCKED,
]


# A newline and a lone ``&`` start another command too; the ``&`` of a redirection (``2>&1``, ``&>``) does not.
_SHELL_CHAIN_RE = re.compile(r"[;|`\n]|\$\(|&&|(?<![<>&])&(?![>&])")
# Strip both single- and double-quoted literals for the tool-invocation scan so
# that a blocked tool name mentioned inside any quoted argument (e.g. a git
# commit message or a grep pattern) does not false-block the command.
# Value/config patterns are scanned against the raw command instead,
# so stripping both quote styles here is safe.
_QUOTED_LITERAL_RE = re.compile(r"'[^']*'|\"[^\"]*\"")


def _has_shell_chain(command: str) -> bool:
    """True if *command* contains a shell-chaining operator after the first token.

    A command like ``grep '' /dev/null; blocked-cmd`` starts
    with a read-only prefix but chains a blocked command. The allowlist must
    not short-circuit when a chain operator is present.
    """
    # A quoted literal chains nothing, but a double-quoted substitution still runs its command.
    unquoted = _QUOTED_LITERAL_RE.sub(
        lambda quoted: "$(" if quoted[0].startswith('"') and _SUBSTITUTION_RE.search(quoted[0]) else " ",
        command.strip(),
    )
    return bool(_SHELL_CHAIN_RE.search(unquoted))


# Leaders whose heredoc body is post/commit DATA (a PR/issue/MR body or a commit
# message), never executed — so a blocked-tool phrase inside such a heredoc is
# documentation, not an invocation, and must not trip the denylist. A heredoc fed
# to an INTERPRETER (``bash <<EOF docker compose up EOF``) is NOT in this set, so
# its body stays scanned and a real bypass piped to a shell still blocks.
_FORGE_HEREDOC_LEADERS: frozenset[str] = frozenset({"gh", "glab", "git"})

# A heredoc: ``<<['"]?DELIM['"]?`` on a command line, then a body up to a line
# that is just DELIM. ``body`` is the content between the intro line and the
# closing delimiter.
_HEREDOC_BODY_RE = re.compile(
    r"<<-?\s*['\"]?(?P<delim>\w+)['\"]?[^\n]*\n(?P<body>.*?)\n[ \t]*(?P=delim)\b",
    re.DOTALL,
)

# A shell interpreter EXECUTES its ``-c`` argument, so that argument is command
# TEXT the denylist must scan rather than a quoted literal to strip — the same
# reasoning that keeps an interpreter-fed heredoc body scanned above. Only a match
# whose interpreter word sits OUTSIDE every quoted span is an invocation, so a
# ``git commit -m "repro with bash -c 'pip install x'"`` message stays data.
_INTERPRETER_C_PAYLOAD_RE = re.compile(
    r"(?:\S*/)?(?:sh|bash|zsh|dash|ksh)\s+(?:-\S+\s+)*-\S*c\S*\s+(?:'(?P<sq>[^']*)'|\"(?P<dq>[^\"]*)\")"
)
# ``bash -c "sh -c '…'"`` is a real shape; an unbounded walk is not, and a hook
# must never hang.
_MAX_INTERPRETER_NESTING = 4

# Command separators that end one command and begin the next.
_CMD_SEP_SPLIT_RE = re.compile(r"\|\||&&|[;|&\n]")

# A command substitution runs its inner command whatever leads the segment.
_SUBSTITUTION_RE = re.compile(r"\$\(|`")


def _heredoc_owner_leader(prefix: str) -> str:
    """Return the executable leading the command that introduces a heredoc.

    ``prefix`` is the command text up to the ``<<`` operator; a heredoc attaches
    to the command on its line, so the owner is the first non-env-assignment
    token of the last command segment in ``prefix`` (after the final
    ``;``/``|``/``&&``/``||``/newline). The basename is returned so a path-form
    leader (``/usr/bin/gh``) matches a bare ``gh``.
    """
    last_segment = _CMD_SEP_SPLIT_RE.split(prefix)[-1]
    for token in last_segment.split():
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token):
            continue
        return PurePosixPath(token).name
    return ""


def _strip_forge_heredoc_bodies(command: str) -> str:
    """Blank heredoc bodies fed to a ``gh``/``glab``/``git`` command.

    A heredoc feeding a forge/git posting command (``gh pr create --body-file -
    <<EOF … EOF``, ``git commit -F - <<EOF … EOF``) is the PR/issue/MR body or
    commit message — pure DATA the command never executes. A blocked-tool phrase
    inside it (``docker compose up`` documented in a PR body) is text, not an
    invocation, so it must not trip the denylist. Only forge/git-owned heredocs
    are blanked: a heredoc fed to an interpreter (``bash <<EOF docker compose up
    EOF``) keeps its body scanned, so a real bypass piped to a shell still blocks.
    """

    def blank(match: "re.Match[str]") -> str:
        if _heredoc_owner_leader(command[: match.start()]) not in _FORGE_HEREDOC_LEADERS:
            return match.group(0)
        body_start = match.start("body") - match.start()
        body_end = match.end("body") - match.start()
        whole = match.group(0)
        return whole[:body_start] + " " + whole[body_end:]

    return _HEREDOC_BODY_RE.sub(blank, command)


def _executing_segments(quote_stripped: str, *, t3_is_allowlisted: bool = True) -> str:
    """*quote_stripped* minus the segments a ``t3``/read-only leader owns.

    A segment led by ``grep``/``cat``/``t3`` READS a blocked tool's name as an
    argument; it cannot invoke it. Scanning it produced the Class-W false positive
    (``rg manage.py runserver src && t3 loop status`` denied for grepping the
    phrase), because a chain disables the leader allowlist for the WHOLE command as soon
    as a chain operator appears. Dropping only the read-only segments keeps every
    other segment scanned, so ``grep x; pip install y`` still denies on segment two.

    A segment carrying a command substitution keeps its scan: ``echo $(pip install
    x)`` runs the inner command despite the read-only leader.
    """
    kept = [
        segment
        for segment in _CMD_SEP_SPLIT_RE.split(quote_stripped)
        if _SUBSTITUTION_RE.search(segment) or not _leader_is_allowlisted(segment, t3_is_allowlisted=t3_is_allowlisted)
    ]
    return "\n".join(kept)


def _leader_is_allowlisted(segment: str, *, t3_is_allowlisted: bool = True) -> bool:
    leader = segment.lstrip()
    if t3_is_allowlisted and _T3_CMD_PREFIX_RE.match(leader):
        return True
    return bool(_READONLY_CMD_PREFIX_RE.match(leader))


def _headed_browser_deny(command: str) -> str | None:
    """The deny reason when *command* RUNS a browser headed, else None.

    Scanned BEFORE the ``t3``/read-only leader short-circuit, and with ``t3``
    dropped from the allowlist, because ``t3 <overlay> e2e run --headed`` is the
    exact shape the short-circuit waves through: a flag whose whole point is that
    it must never run cannot depend on which verb spells it.

    Narrow on purpose: the flag AND a browser-run verb must sit in the SAME shell
    segment. Read-only leaders stay allowlisted and quoted text is still stripped,
    so documenting the flag — a doc line, a commit message, a heredoc script body
    carrying it as test data — reads as the data it is rather than an invocation.
    """
    executing = _executing_segments(_QUOTED_LITERAL_RE.sub(" ", command), t3_is_allowlisted=False)
    for segment in _CMD_SEP_SPLIT_RE.split(executing):
        if _HEADED_FLAG_RE.search(segment) and _BROWSER_RUN_VERB_RE.search(segment):
            return _HEADED_BROWSER_DENY_REASON
    return None


def _interpreter_payloads(command: str) -> list[str]:
    """The command texts a shell interpreter would EXECUTE from a ``-c`` argument.

    A match whose interpreter word starts inside a quoted span is that span's
    text, not an invocation, so it contributes nothing.
    """
    payloads: list[str] = []
    pending = [command]
    for _ in range(_MAX_INTERPRETER_NESTING):
        found: list[str] = []
        for text in pending:
            quoted = [(m.start(), m.end()) for m in _QUOTED_LITERAL_RE.finditer(text)]
            found.extend(
                match.group("sq") or match.group("dq") or ""
                for match in _INTERPRETER_C_PAYLOAD_RE.finditer(text)
                if not any(start <= match.start() < end for start, end in quoted)
            )
        pending = [payload for payload in found if payload]
        if not pending:
            break
        payloads.extend(pending)
    return payloads


def _denylist_reason(command: str) -> str | None:
    """The two-phase denylist verdict: RAW scan for value/config, quote-stripped for tools."""
    # A heredoc feeding a gh/glab/git posting command is the PR/commit BODY —
    # pure data. Blank those bodies before the denylist scans so a blocked-tool
    # phrase documented in a body (``docker compose up`` in a PR description) is
    # not read as an invocation; a heredoc fed to an interpreter keeps its body.
    scan_command = _strip_forge_heredoc_bodies(command)
    # Scan VALUE/CONFIG patterns against the (body-stripped) raw command so that
    # quoting the value (e.g. ``git -c "core.hooksPath=/dev/null"``) cannot evade
    # the gate — a real bypass is never inside a forge heredoc body.
    for pattern, reason in VALUE_BYPASSES:
        if pattern.search(scan_command):
            return reason + " If `t3` fails, fix the CLI — do not work around it."
    # Scan TOOL-INVOCATION patterns against a quote-stripped copy so that a
    # blocked tool name that appears only inside a quoted commit message or grep
    # argument (e.g. ``git commit -m 'fix: handle pip install edge case'``) does
    # not false-block the command.  Real blocked invocations are unquoted and
    # still match the stripped target.
    quote_stripped = _QUOTED_LITERAL_RE.sub(" ", scan_command)
    for pattern, reason in _QUOTE_STRIPPED_BLOCKED:
        if pattern.search(_executing_segments(quote_stripped)):
            return reason + " If `t3` fails, fix the CLI — do not work around it."
    return None


def _unconditional_reason(command: str) -> str | None:
    """The refusals no ``t3``/read-only leader allowlist may wave through."""
    # Checked FIRST — even before t3/read-only bypass — because agents must
    # never opt in to remote pg_dump regardless of the surrounding command.
    if _REMOTE_DUMP_ENV_RE.search(command):
        return _REMOTE_DUMP_DENY_REASON
    if headed := _headed_browser_deny(command):
        return headed
    scan_command = _strip_forge_heredoc_bodies(command)
    for pattern, reason in REDIRECT_BYPASSES:
        if pattern.search(scan_command):
            return reason + " If `t3` fails, fix the CLI — do not work around it."
    return None


def deny_match(command: str) -> str | None:
    """Return a deny reason for *command*, or None if it should pass through."""
    if reason := _unconditional_reason(command):
        return reason
    stripped = command.lstrip()
    # Only honor the readonly/t3 prefix allowlist when there is no shell
    # chaining operator in the command. ``grep x /dev/null; pip install y``
    # starts with a read-only prefix but chains a blocked write — the gate
    # must inspect the full command rather than short-circuiting on the prefix.
    if not _has_shell_chain(command) and (_T3_CMD_PREFIX_RE.match(stripped) or _READONLY_CMD_PREFIX_RE.match(stripped)):
        return None
    if reason := _denylist_reason(command):
        return reason
    # The quote-stripping above erases the payload of a `bash -c "…"`, which the
    # interpreter EXECUTES — so each payload gets the same two-phase scan.
    for payload in _interpreter_payloads(command):
        if reason := _denylist_reason(payload):
            return reason
    return None


def handle_block_direct_commands(data: dict) -> bool:
    """Block Bash commands that bypass the t3 CLI.

    Returns True when a deny was emitted (caller should stop the handler chain).
    The deny routes through the shared ``emit_pretooluse_deny`` chokepoint, which applies
    the circuit breaker before ``gate_decision`` writes the deny.
    """
    if data.get("tool_name") != "Bash":
        return False
    command = data.get("tool_input", {}).get("command", "")
    if not command:
        return False
    reason = deny_match(command)
    if reason is None:
        return False
    return emit_pretooluse_deny(reason, gate_id="direct_command")
