"""PreToolUse: refuse a raw MR/PR create on a repo that declares a non-owner author.

A repo may be set up with two identities: a bot account writes its MRs and a person reviews
them. Only a teatree create path consults that declaration
(``authoring_credential.gitlab_token_for_remote``); a raw ``glab mr create`` / ``gh pr
create`` writes under whatever credential the forge CLI itself carries — the owner's — and a
forge bars an author from approving their own MR. GitLab answers that refusal with **HTTP
401, not 403**, so the defect surfaces days later as an indistinguishable dead-token error
and sends the reader chasing credentials.

Deliberately narrower in SCOPE than the sibling out-of-band-MERGE gate. That gate is right to
block on repo MANAGED-ness — an out-of-band merge bypasses the FSM on any managed repo
regardless of who authors it. A raw create's defect is identity-specific: it only produces an
unapprovable MR on a repo that DECLARES a non-owner author
such declaration (teatree's own upstream, ``teatree``, chief among them) is authored
by the owner regardless of which surface opens the MR, so a raw create there is not this
gate's business — blocking it there denies the documented upstream-contribution flow for a
defect that provably cannot occur. Detection is the pure :mod:`teatree.hooks.raw_create_detect`
leaf; the scope is decided by the tri-state TARGET classification — a target that DECLARES a
distinct author BLOCKS regardless of cwd, a target that parses and declares none ALLOWS on its
own evidence, and only a target that does not parse consults the cwd (fail-safe to BLOCK when
the cwd cannot be classified either).

Never-lockout: the deny routes through
``fail_open_or_deny`` so the self-rescue allowlist + master fail-open switch + circuit
breaker all apply, and both sanctioned paths are named in the refusal — including the
ticketless ``pr ensure-pr``, whose absence from the refusal is what sends the next agent
back to the raw command.

Cold-import safe: stdlib-only module top plus the already-extracted ``mr_cli_fields`` /
``managed_repo`` siblings.
"""

import sys
from pathlib import Path

from hooks.scripts.hook_context import resolve_cwd_repo
from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.pretooluse_deny import fail_open_or_deny

# Alias the bare and ``hooks.scripts.`` names, so a helper patched in a test is the one the router runs.
sys.modules.setdefault("unapprovable_author_create_gate", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.unapprovable_author_create_gate", sys.modules[__name__])

_DENY_PREFIX = "BLOCKED: raw MR/PR create on a repo requiring a non-owner author — "

# Characters a target only carries when the shell still has to expand it, so it names no repo offline.
_DYNAMIC_TARGET_CHARS = frozenset("$`\"'(){}*?")


def raw_create_shape_reason(command: str) -> str | None:
    """The shared leaf's raw-create reason for *command*, or ``None`` when it is not one.

    Fails CLOSED on any import error (a generic reason, so the command is still classified as
    a create) — a broken environment must not weaken the gate; the target check then decides.
    """
    try:
        with teatree_src_on_path():
            from teatree.hooks import raw_create_detect

            return raw_create_detect.raw_create_deny_reason(command)
    except Exception:  # noqa: BLE001 — fail-closed: a broken import must not weaken the create gate
        return _DENY_PREFIX


def _declares_distinct_author(slug_or_remote: str) -> bool:
    """Whether a REGISTERED overlay routes *slug_or_remote* to a non-owner author — resolvable or not.

    An overlay whose scoped credential does not resolve here (``unreachable_in``) still declares
    the repo bot-authored; the raw CLI would then write as the owner and open exactly the MR this
    gate exists to prevent, so that counts as a declaration too. Resolution is by SLUG
    (``slug_from_remote`` is idempotent on a bare ``owner/repo``). A venue that cannot enumerate
    the overlays answers from their static declaration instead; two overlays disagreeing, and a
    static declaration that cannot be read either, fail CLOSED.
    """
    try:
        with teatree_src_on_path():
            from teatree.core.authoring_credential import AmbiguousAuthoringCredentialError, overlay_authoring_for
    except Exception:  # noqa: BLE001 — an unimportable registry is answered by the static declaration
        return _statically_declares_distinct_author(slug_or_remote)
    try:
        authoring = overlay_authoring_for(slug_or_remote)
    except AmbiguousAuthoringCredentialError:
        return True
    except Exception:  # noqa: BLE001 — an unreadable registry is answered by the static declaration
        return _statically_declares_distinct_author(slug_or_remote)
    return authoring.declared is not None or bool(authoring.unreachable_in)


def _statically_declares_distinct_author(slug_or_remote: str) -> bool:
    """Whether an installed overlay's settings module states a non-owner author; unreadable fails CLOSED."""
    try:
        with teatree_src_on_path():
            from teatree.config import overlay_code_defaults
            from teatree.utils.git_remote import slug_from_remote

            declared = overlay_code_defaults.cold_bot_authored_repo_slugs()
            return declared is None or slug_from_remote(slug_or_remote) in declared
    except Exception:  # noqa: BLE001 — fail-closed: an unreadable static declaration must not weaken the gate
        return True


def _cwd_remote(cwd: Path) -> str | None:
    """A synthetic ``https://<host>/<owner>/<repo>`` remote URL for *cwd*, or ``None``.

    ``publish_surface.slug_for_cwd`` resolves OFFLINE (parses ``.git/config`` directly, no
    ``git`` binary needed inside the restricted PreToolUse subprocess) but returns a
    HOST-QUALIFIED slug (``host/owner/repo``) — a shape ``slug_from_remote`` does not strip
    (its host-prefix regexes all require a scheme or ``git@``), so passing it to
    ``https://`` puts it back through the SAME normalization the ``-R``/``--repo`` flag path
    already relies on, rather than teaching a second, divergent slug comparison.
    """
    try:
        with teatree_src_on_path():
            from teatree.hooks import publish_surface

            slug = publish_surface.slug_for_cwd(cwd)
    except Exception:  # noqa: BLE001 — crash-proof: an unresolvable cwd is handled by the caller
        return None
    return f"https://{slug}" if slug else None


def _raw_create_targets(command: str) -> list[str | None]:
    """Each executed create's own target; ``[None]`` (judge by the cwd) when they cannot be read."""
    try:
        with teatree_src_on_path():
            from teatree.hooks import raw_create_detect

            return raw_create_detect.raw_create_targets(command) or [None]
    except Exception:  # noqa: BLE001 — fail-closed: an unreadable target is judged by the cwd
        return [None]


def _classifiable(target: str | None) -> str | None:
    """*target* when it names an ``owner/repo`` offline, else ``None``.

    A numeric project id (``projects/9``) or a shell-expanded one (``--repo "$REPO"``) could be
    any repo, a distinct-author one included, so neither is evidence on its own.
    """
    if target is None or "/" not in target or _DYNAMIC_TARGET_CHARS & set(target):
        return None
    return target


def _target_declares_distinct_author(command: str, cwd: Path | None) -> bool:
    """Whether ANY executed create targets a distinct-author repo, each judged on its own argv.

    Mirrors the out-of-band-merge gate's SHAPE, not its predicate: a classifiable target answers
    on its own evidence (declares a distinct author → BLOCK; a real ``owner/repo`` that declares
    none → ALLOW, regardless of cwd), and an absent, opaque or dynamic target defers to the cwd
    — where an unresolvable remote counts as requiring the block (fail-safe).
    """
    return any(_one_target_declares_distinct_author(target, cwd) for target in _raw_create_targets(command))


def _one_target_declares_distinct_author(target: str | None, cwd: Path | None) -> bool:
    if (classifiable := _classifiable(target)) is not None:
        return _declares_distinct_author(classifiable)
    if cwd is None:
        return True
    cwd_remote = _cwd_remote(cwd)
    if cwd_remote is None:
        return True
    return _declares_distinct_author(cwd_remote)


def handle_block_unapprovable_author_create(data: dict) -> bool:
    """Block a raw ``glab mr create`` / ``gh pr create`` / REST MR-create on a distinct-author repo.

    Fires only when the command really is a raw create (action-aware —
    never a heredoc body, quoted operand or ``#`` comment), and the target repo declares a
    distinct author. Everything else ALLOWS — including a managed repo (teatree's own
    upstream among them) that declares no such credential, since a raw create there cannot
    produce an unapprovable MR.
    """
    if data.get("tool_name") != "Bash":
        return False
    command = data.get("tool_input", {}).get("command", "")
    if not command:
        return False
    shape_reason = raw_create_shape_reason(command)
    if shape_reason is None:
        return False
    if not _target_declares_distinct_author(command, resolve_cwd_repo(data)):
        return False
    return fail_open_or_deny(data, f"{_DENY_PREFIX}{shape_reason}", gate_id="unapprovable_author_create")
