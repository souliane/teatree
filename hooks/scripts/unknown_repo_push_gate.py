"""PreToolUse: block-unknown-repo-push (SCOPE gate).

A ``git push`` carries commits to a remote. An instance that opts in (``require_owned_repo_approval``
with a declared ``owned_repos`` scope) has a push outside that scope refused, with the ask to have the new
repository allowed; the verdict is :mod:`teatree.core.gates.owned_repo_guard`'s. The remote is the push's own
positional (a URL or a remote name), else ``origin``.

Never-lockout: a per-call ``[gate-escape:unknown_repo_push: <reason>]`` token ALLOWs, an unresolvable
landing directory or remote fails OPEN, and the deny routes through ``fail_open_or_deny`` so the
self-rescue allowlist + master fail-open switch + circuit breaker all apply.
"""

import re
import sys
from importlib import import_module
from pathlib import Path

from hooks.scripts.django_bootstrap import bootstrap_teatree_django
from hooks.scripts.hook_context import resolve_cwd_repo
from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.mr_cli_fields import strip_quoted_and_heredoc
from hooks.scripts.pretooluse_deny import fail_open_or_deny

# Alias the bare and ``hooks.scripts.`` names, so a helper patched in a test is the one the router runs.
sys.modules.setdefault("unknown_repo_push_gate", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.unknown_repo_push_gate", sys.modules[__name__])

# A real push to a remote — not a local/query form. ``--dry-run`` (and ``-n``)
# perform no write, so they are exempt. A bare ``git push`` (no remote arg)
# still pushes the current branch, so the remote token is not required. The
# verb is anchored at a COMMAND position (start of the command or after a
# separator) and git's global flags may sit between ``git`` and ``push`` —
# ``git -C <dir> push`` is the form every sibling gate already handles, and
# requiring the two words adjacent let it through unevaluated.
_PUSH_PREFIX = (
    r"(?:^|[;&|\n]\s*)(?:sudo\s+)?git\s+"
    r"(?:(?:(?:-C|-c|--git-dir|--work-tree|--namespace|--config-env)(?:=\S+|\s+\S+)|-[pP]|--[a-z][a-z-]*(?:=\S+)?)\s+)*"
)
#: A quoted word that can name a remote: the quotes are the shell's, the address is the push's.
_QUOTED_ADDRESS_RE = re.compile(r"""(["'])([^\s"']*[:/][^\s"']*)\1""")
_SCOPE_GIT_PUSH_RE = re.compile(_PUSH_PREFIX + r"push\b")
_SCOPE_SEGMENT_END_RE = re.compile(r"[\n|;&]")
_SCOPE_DRY_RUN_ARG_RE = re.compile(r"(?:^|\s)(?:--dry-run|-n)(?=\s|=|$)")
_FLAGS_WITH_A_VALUE = frozenset({"-o", "--push-option", "--receive-pack", "--exec"})
_REPO_FLAG = "--repo"
_HOSTED_SLUG_RE = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+/")


def _writing_push_arguments(skeleton: str) -> list[list[str]]:
    """The argument words of every push in *skeleton* that actually WRITES to a remote.

    The dry run is an EXEMPTION, so it is read off ONE push's own arguments — the
    text from its verb to the next command separator or the next push — never off
    the whole command: a whole-command search hands one push's ``--dry-run`` to
    every other push chained beside it, so ``git push --dry-run x && git push y``
    exempted its live half. A skeleton carrying no push writes nothing.
    """
    pushes = list(_SCOPE_GIT_PUSH_RE.finditer(skeleton))
    writing: list[list[str]] = []
    for index, push in enumerate(pushes):
        start = push.end()
        end = pushes[index + 1].start() if index + 1 < len(pushes) else len(skeleton)
        separator = _SCOPE_SEGMENT_END_RE.search(skeleton, start, end)
        arguments = skeleton[start : separator.start() if separator else end]
        if not _SCOPE_DRY_RUN_ARG_RE.search(arguments):
            writing.append(arguments.split())
    return writing


def _remote_word(arguments: list[str]) -> str:
    """The push's remote: its first positional word, else what ``--repo`` names, else ``""``."""
    named = ""
    words = iter(arguments)
    for word in words:
        flag, joined, value = word.partition("=")
        if flag == _REPO_FLAG:
            named = value if joined else next(words, "")
        elif word in _FLAGS_WITH_A_VALUE:
            next(words, "")
        elif not word.startswith("-"):
            return word
    return named


def _push_target_dir(command: str, cwd: Path | None) -> Path | None:
    """The dir whose repo this push LANDS in, or ``None`` when it cannot be pinned.

    Resolved by the canonical static resolver
    :func:`teatree.hooks._commit_repo_dir.resolve_commit_dir`, the same one
    ``main_clone_guard`` uses, so ``git -C <dir>``, ``cd <dir> &&`` and
    ``--git-dir`` all name the repo actually being pushed. Keying on the ambient
    ``cwd`` instead classified the SESSION's repo, and a session sits in one repo
    while pushing to another all day.

    ``None`` — the fail-OPEN answer — for an unresolvable target (the
    sentinel, no cwd, a resolver that cannot be imported): an unknown target is
    not evidence that a push leaves the declared scope.
    """
    try:
        with teatree_src_on_path():
            from teatree.hooks._commit_repo_dir import (  # noqa: PLC2701 — cold-hook import
                UNRESOLVABLE_REPO_DIR,
                resolve_commit_dir,
            )

            landing = resolve_commit_dir(command, cwd)
        if landing == UNRESOLVABLE_REPO_DIR or not isinstance(landing, Path):
            return None
    except Exception:  # noqa: BLE001 — fail OPEN; an unimportable resolver must not wedge a push.
        return None
    return landing if landing.is_dir() else None


def _remote_slug(remote_word: str, landing: Path) -> str:
    """``host/owner/repo`` of the push's remote, or ``""`` when it cannot be resolved offline."""
    try:
        with teatree_src_on_path():
            offline = import_module("teatree.hooks.git_config_offline")
            visibility = import_module("teatree.hooks._repo_visibility")
            is_url = "://" in remote_word or ":" in remote_word
            url = remote_word if is_url else offline.origin_url(landing, remote_word or "origin")
            return str(visibility.slug_for_remote_url(url))
    except Exception:  # noqa: BLE001 — fail OPEN; an unreadable remote must not wedge a push.
        return ""


_UNKNOWN_REPO_PUSH_REASON = (
    "BLOCKED: `git push` targets `{slug}`, which is outside every declared repository scope (`owned_repos`): ask "
    "to have the new repository allowed. "
    "If this is a vetted one-off, append `[gate-escape:unknown_repo_push: <reason>]` to the command."
)


def _outside_declared_scope(slug: str) -> bool:
    """Whether the declared repository scope holds a push to *slug*; an unreadable scope allows it."""
    with teatree_src_on_path():
        if not bootstrap_teatree_django():
            return False
        guard = import_module("teatree.core.gates.owned_repo_guard")
        return guard.classify_active_push(slug) is guard.PushScopeVerdict.REQUIRE_APPROVAL


def handle_block_unknown_repo_push(data: dict) -> bool:
    """Refuse a writing ``git push`` whose remote is outside the declared repository scope.

    Fires only for a ``Bash`` ``git push`` that writes (``--dry-run`` / ``-n`` are exempt) whose
    landing dir resolves and whose remote resolves to a slug outside the scope. The
    verb is matched against the quote/heredoc-stripped skeleton, as in every sibling gate: the
    same words inside a ``-m`` message or a heredoc body are text, not an invocation.

    Every other case ALLOWS: no declared scope, a non-push command, a dry-run, an unresolvable target or remote, a
    remote with no host (a path on this machine).
    The deny routes through :func:`fail_open_or_deny` so the self-rescue allowlist, the master
    fail-open switch and the circuit breaker all apply (never-lockout).
    """
    if data.get("tool_name") != "Bash":
        return False
    command = data.get("tool_input", {}).get("command", "")
    if not command:
        return False
    pushes = _writing_push_arguments(strip_quoted_and_heredoc(_QUOTED_ADDRESS_RE.sub(r"\2", command)))
    if not pushes:
        return False
    landing = _push_target_dir(command, resolve_cwd_repo(data))
    if landing is None:
        return False
    for arguments in pushes:
        slug = _remote_slug(_remote_word(arguments), landing)
        if _HOSTED_SLUG_RE.match(slug) and _outside_declared_scope(slug):
            return fail_open_or_deny(data, _UNKNOWN_REPO_PUSH_REASON.format(slug=slug), gate_id="unknown_repo_push")
    return False
