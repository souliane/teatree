"""SessionStart: the one context write a starting session gets — recovered snapshot, parked hand-off, advisories.

A compaction is recovered here and not at ``PostCompact``: the client reads no output of a ``PostCompact`` hook, and the
next event it does read is ``SessionStart`` with ``source == "compact"``.
"""

import tempfile
from pathlib import Path

from hooks.scripts import state_files
from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.precompact_snapshot import T3_TEMP_PREFIX
from hooks.scripts.resume_admission import resume_admission_advisory
from hooks.scripts.session_handover_pickup import claim_session_handover
from hooks.scripts.session_start_delivery import StartClaims
from hooks.scripts.session_start_hook_budget import session_start_hook_budget_advisory

_TMP_DIR = Path(tempfile.gettempdir())
_ACCOUNT_SWITCH_DIRECTIVE = (
    "TEATREE — Claude account switch detected (`/login`).\n\n"
    "The active Claude account changed since teatree last recovered. The cached per-account token health "
    "goes stale on a switch — an exhausted verdict is trusted until its window resets, so the governor keeps "
    "denying every dispatch on the OLD account's exhaustion — and the in-process "
    "backend cache still holds the old account's state. Run `t3 setup recover-account-switch` NOW. It "
    "invalidates the backend cache, expires the token-health cache so the next `t3 tokens` re-probes, and "
    "records the new fingerprint — which is what stops this notice repeating every session. This fires only "
    "on an ACTUAL switch, so it is a rare one-off, not a session-start ritual. Do NOT reach for "
    "`t3 doctor check` instead: it is containerized and sweeps every check, costing MINUTES, and it must "
    "never sit on the session-start path."
)


def _find_temp_files(session_id: str) -> list[Path]:
    """Find t3 temp files for this session in STATE_DIR and _TMP_DIR."""
    results: list[Path] = []
    session_glob = f"{T3_TEMP_PREFIX}{session_id}-*.md"
    for search_dir in (state_files.STATE_DIR, _TMP_DIR):
        if search_dir.is_dir():
            results.extend(sorted(search_dir.glob(session_glob)))
    if _TMP_DIR.is_dir():
        for f in sorted(_TMP_DIR.glob(f"{T3_TEMP_PREFIX}*.md")):
            if f not in results:
                results.append(f)
    return results


def _recover_snapshot_context(session_id: str) -> str | None:
    """Build the recovery directive from saved snapshots, or ``None``.

    Returns ``None`` when there is nothing to recover (no files, or only
    empty ones) so the caller can decide whether to emit anything.
    """
    files = _find_temp_files(session_id)
    if not files:
        return None

    parts: list[str] = []
    for f in files:
        try:
            content = f.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if content:
            parts.append(f"## {f.name}\n\n{content}")

    if not parts:
        return None

    return (
        "PRE-COMPACTION SNAPSHOTS RECOVERED — the following files were saved before "
        "context compaction. Read them to resume where you left off, then delete the "
        "temp files when done:\n\n" + "\n\n---\n\n".join(parts)
    )


def _autocompact_kill_switch_advisory() -> str | None:
    """Return the advisory text when the harness kill-switch trips.

    The Claude Code harness silently disables auto-compaction on
    1M-capable models unless an
    explicit CLAUDE_CODE_AUTO_COMPACT_WINDOW (or settings.json
    autoCompactWindow) is set — CLAUDE_AUTOCOMPACT_PCT_OVERRIDE
    alone is silently dropped. The advisory tells the agent the
    matching env-var fix so it can patch ~/.claude/settings.json
    itself (see :mod:`teatree.core.autocompact_advisory` for the full
    decoded harness logic). Best-effort: any import / lookup failure
    returns None so the SessionStart directive always emits.
    """
    try:
        with teatree_src_on_path():
            from teatree.core.autocompact_advisory import AutocompactConfig, advisory_text

            return advisory_text(AutocompactConfig.from_env())
    except Exception:  # noqa: BLE001 — crash-proof hook: any failure degrades silently, never breaks the tool call
        return None


def _account_switch_advisory() -> str | None:
    """Return the advisory when a `/login` account switch is pending.

    Uses the pure, Django-free fingerprint reader so the SessionStart hot path
    stays fast and crash-proof: compares the active ``oauthAccount.accountUuid``
    against the last-recovered one. Pure-read — does NOT record the new
    fingerprint or reset the cache — the bounded recovery the directive names is
    `t3 setup recover-account-switch` — so the directive keeps firing every
    session until that recovery runs. Any import / read failure returns None so
    the directive never blocks.
    """
    try:
        with teatree_src_on_path():
            from teatree.core.account_fingerprint import fingerprint_switched

            return _ACCOUNT_SWITCH_DIRECTIVE if fingerprint_switched() else None
    except Exception:  # noqa: BLE001 — never block SessionStart on a fingerprint read hiccup
        return None


def _start_session(context: str, session_id: str, source: str) -> None:
    claims = StartClaims()
    claims.deliver(_merge_session_start_context(context, session_id, source, claims))


def _merge_session_start_context(context: str, session_id: str, source: str, claims: StartClaims) -> str:
    """Merge what a starting session needs into the ONE SessionStart stdout write (a second JSON write is invalid).

    A compact resume reads back the PreCompact snapshot. A fresh or non-owner session claims an
    unclaimed hand-off (``claim_next`` excludes its own, so a compact never re-injects it). The
    auto-compact kill-switch advisory rides along. Each claim registers its hand-back on *claims*, so a
    write that never reaches the session loses none of them.
    """
    if source == "compact":
        recovered = _recover_snapshot_context(session_id)
        if recovered is not None:
            context = f"{recovered}\n\n---\n\n{context}"

    handover = claim_session_handover(session_id, claims)
    if handover is not None:
        context = f"{handover}\n\n---\n\n{context}"

    autocompact = _autocompact_kill_switch_advisory()
    leading = (
        _account_switch_advisory(),
        session_start_hook_budget_advisory(),
        resume_admission_advisory(session_id, source),
    )
    if autocompact:
        context = f"{context}\n\n---\n\n{autocompact}"
    for advisory in leading:
        if advisory:
            context = f"{advisory}\n\n---\n\n{context}"
    return context


def handle_session_start_bootstrap(data: dict) -> None:
    """Merge what a starting session needs — snapshot recovery, a parked hand-off, the advisories.

    The router reaches this only in the factory's SDK lane or in an attended session that opted in
    with ``/t3:interactive`` (``session_opt_in``); every SessionStart path merges, so snapshot-recovery
    and hand-off context are never dropped.
    """
    session_id = data.get("session_id", "")
    if not session_id:
        return
    _start_session("", session_id, data.get("source", ""))
