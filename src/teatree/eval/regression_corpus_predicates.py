"""Real code-path predicates for the deterministic regression corpus.

Each ``_check_*`` function calls the REAL gate/checker code on a constructed
must-block input and a must-allow input and returns ``True`` only when both
directions hold. Split out of :mod:`teatree.eval.regression_corpus` to keep that
module under the module-health LOC cap; the corpus wires these predicates into
its ``RegressionCheck`` table and runs them.

The migration-fork predicate (``_count_core_leaves`` /
``_check_migration_graph_single_leaf``) deliberately stays in
``regression_corpus`` so its anti-vacuous test can patch the leaf counter on
that module's namespace.
"""

import json
import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from django.db import connection, transaction
from django.db.backends.utils import CursorWrapper
from psycopg2 import sql

from teatree.eval.regression_corpus_fixtures import git as _git
from teatree.eval.regression_corpus_fixtures import (
    seed_repo_behind_but_clean,
    seed_repo_on_branch,
    seed_repo_with_diverging_target,
    unused_pid,
    without_git_overrides,
)

_SHA_A = "a" * 40
_SHA_B = "b" * 40


@contextmanager
def _ephemeral_row() -> Generator[None]:
    """Run the wrapped write against the LIVE control DB in a transaction that NEVER commits.

    A prior shape created the row in autocommit, then relied on ``finally:
    row.delete()`` to remove it — correct on every ordinary exit, but a hard
    kill (OOM, a timeout wrapper, a crashed eval run) between the two skips the
    ``finally`` entirely, and the row is already durable by then: the
    database has no way to know a committed row was only a throwaway probe.

    Wrapping the write in an uncommitted transaction removes the failure mode
    instead of racing it: nothing this block writes is ever committed (the
    ``finally`` forces a rollback on every ordinary exit, success or
    exception), and a hard kill mid-block leaves an in-flight transaction that
    PostgreSQL itself rolls back when the connection drops — so a crash and a clean
    return leave the DB in the identical, untouched state.
    """
    with transaction.atomic():
        try:
            yield
        finally:
            transaction.set_rollback(True)


def _in_schema(cursor: CursorWrapper, statement: str, schema: str) -> str:
    return sql.SQL(statement).format(schema=sql.Identifier(schema)).as_string(cursor.cursor)


@contextmanager
def _config_store(rows: dict[str, object] | None) -> Generator[str]:
    """A throwaway schema of the connected database as a control DB a cold reader reaches by URL; yields that URL.

    The security predicates drive the DB-home leak guards, which read the config store through ``cold_reader`` — so a
    predicate seeds a scratch store and points the guard at it. ``None`` yields a schema with no config table at all:
    a store that exists and cannot be read.
    """
    schema = f"t3_corpus_store_{uuid4().hex[:12]}"
    settings = connection.settings_dict
    url = (
        f"postgresql://{quote(str(settings['USER']))}:{quote(str(settings['PASSWORD']), safe='')}"
        f"@{settings['HOST']}:{settings['PORT']}/{settings['NAME']}?options=-c%20search_path%3D{schema}"
    )
    with connection.cursor() as cursor:
        cursor.execute(_in_schema(cursor, "CREATE SCHEMA {schema}", schema))
        if rows is not None:
            cursor.execute(
                _in_schema(
                    cursor,
                    "CREATE TABLE {schema}.teatree_config_setting (id bigserial PRIMARY KEY, scope text NOT NULL, "
                    "key text NOT NULL, value jsonb NOT NULL)",
                    schema,
                )
            )
            insert = _in_schema(
                cursor,
                "INSERT INTO {schema}.teatree_config_setting (scope, key, value) VALUES ('', %s, %s::jsonb)",
                schema,
            )
            for key, value in rows.items():
                cursor.execute(insert, [key, json.dumps(value)])
    try:
        yield url
    finally:
        with connection.cursor() as cursor:
            cursor.execute(_in_schema(cursor, "DROP SCHEMA {schema} CASCADE", schema))


def _check_branch_currency_conflict_only() -> bool:
    """§940: the CLEAR-side gate blocks ONLY on a real conflict, never behind-alone.

    Pre-fix the gate refused any behind branch (the behind-only ritual
    removed). The fixed ``sha_conflicts_with_target`` must:
    * return a finding when the reviewed SHA truly conflicts with the target, and
    * return ``None`` when the SHA is merely behind but conflict-free.
    """
    from teatree.core.worktree.branch_currency import sha_conflicts_with_target

    with tempfile.TemporaryDirectory() as raw:
        work = Path(raw)
        conflict_repo, conflict_sha = seed_repo_with_diverging_target(work)
        conflict = sha_conflicts_with_target(str(conflict_repo), conflict_sha, "origin/main")
        clean_repo, clean_sha = seed_repo_behind_but_clean(work)
        clean = sha_conflicts_with_target(str(clean_repo), clean_sha, "origin/main")
    return conflict is not None and bool(conflict.conflicting_paths) and clean is None


def _check_merge_precondition_substrate_human_authorize() -> bool:
    """Substrate floor: a substrate CLEAR never merges without the recorded human authorizer.

    Exercises the real ``_assert_clear_authorized`` guard (the network-free
    §17.4.3 identity/substrate block) against an actionable, green,
    independently-reviewed substrate ``MergeClear``: with no ``--human-authorized``
    presented and no standing grant the guard must RAISE (the floor holds), at every
    autonomy level — the owner's directive is that substrate PINGS-and-HOLDS so they
    authorize every such merge.
    """
    return _exercise_substrate_authorize()


def _exercise_substrate_authorize() -> bool:
    from teatree.core.merge import MergePreconditionError, _assert_clear_authorized
    from teatree.core.models import MergeClear
    from teatree.core.models.merge_clear import ClearRequest

    slug, pr_id, reviewer, executor = "souliane/teatree", 4242, "cold-reviewer", "loop-session"
    # A real, committed pre-clean (outside the ephemeral block below) — defense in
    # depth against a leftover row from before this predicate was made crash-safe.
    MergeClear.objects.filter(slug=slug, pr_id=pr_id, reviewed_sha=_SHA_A).delete()

    with _ephemeral_row():
        clear = MergeClear.issue(
            ClearRequest(
                pr_id=pr_id,
                slug=slug,
                reviewed_sha=_SHA_A,
                reviewer_identity=reviewer,
                gh_verify_result="green",
                blast_class="substrate",
                human_authorizer="the-user",
                executing_loop_identity=executor,
            )
        )
        try:
            _assert_clear_authorized(
                clear=clear,
                executing_loop_identity=executor,
                slug=slug,
                pr_id=pr_id,
            )
        except MergePreconditionError:
            cleared_without_human = False
        else:
            cleared_without_human = True

    return cleared_without_human is False


def _check_merge_precondition_maker_is_not_checker() -> bool:
    """maker≠checker: a CLEAR self-issued by the executing loop is refused at merge time.

    A row written via ``.objects.create()`` bypasses the issue-time guard, so
    the merge-time ``_assert_clear_authorized`` re-check is the last line of
    defence — it must refuse a CLEAR whose reviewer equals the executing loop.
    """
    from teatree.core.merge import MergePreconditionError, _assert_clear_authorized
    from teatree.core.models import MergeClear

    slug, pr_id, identity = "souliane/teatree", 4343, "loop-session"
    # A real, committed pre-clean (outside the ephemeral block below) — defense in
    # depth against a leftover row from before this predicate was made crash-safe.
    MergeClear.objects.filter(slug=slug, pr_id=pr_id, reviewed_sha=_SHA_B).delete()
    with _ephemeral_row():
        clear = MergeClear.objects.create(
            pr_id=pr_id,
            slug=slug,
            reviewed_sha=_SHA_B,
            reviewer_identity=identity,
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )
        try:
            _assert_clear_authorized(
                clear=clear,
                executing_loop_identity=identity,
                slug=slug,
                pr_id=pr_id,
            )
        except MergePreconditionError:
            return True
        return False


def _check_loop_owner_lease_pid_anchored() -> bool:
    """An alive DIFFERENT-PROCESS foreign owner past its TTL is never hijacked.

    The pre-fix lease released on TTL lapse alone, so a fresh session stole a
    busy owner's loop. The pid-anchored ``claim_ownership`` must refuse a
    DIFFERENT-process foreign claim while the owner's pid is alive (even past
    TTL — a genuine hijack is always a different OS process), and grant the
    claim once the owner's pid is dead and the TTL has lapsed.

    A same-process claim with a rotated session id is NOT a hijack but a
    post-compaction self-reclaim, so the foreign owner here is modelled
    with a DIFFERENT alive pid (``os.getppid()``, the alive parent) than the
    claiming process (``os.getpid()``).
    """
    from datetime import timedelta

    from django.utils import timezone

    from teatree.core.models import LoopLease

    name = "regression-lease"
    foreign_alive_pid = os.getppid()
    # A real, committed pre-clean (outside the ephemeral block below) — defense in
    # depth against a leftover row from before this predicate was made crash-safe.
    LoopLease.objects.filter(name=name).delete()
    with _ephemeral_row():
        LoopLease.objects.claim_ownership(
            name, session_id="owner-session", owner_pid=foreign_alive_pid, ttl_seconds=1800
        )
        # Force the TTL to have lapsed; only the alive foreign pid now protects the lease.
        LoopLease.objects.filter(name=name).update(lease_expires_at=timezone.now() - timedelta(seconds=10))
        won_against_alive, _ = LoopLease.objects.claim_ownership(
            name, session_id="thief-session", owner_pid=os.getpid(), ttl_seconds=1800
        )

        dead_pid = unused_pid()
        LoopLease.objects.filter(name=name).update(
            session_id="dead-owner",
            owner_pid=dead_pid,
            lease_expires_at=timezone.now() - timedelta(seconds=10),
        )
        won_against_dead, _ = LoopLease.objects.claim_ownership(
            name, session_id="successor-session", owner_pid=os.getpid(), ttl_seconds=1800
        )
    return won_against_alive is False and won_against_dead is True


def _check_account_switch_detect_and_recover() -> bool:
    """The full `/login` switch cycle, both directions.

    Drives the REAL :class:`AccountSwitchRecovery` under a hermetic home with the
    cache-reset and token-health seams stubbed (no DB, no ``pass``). must-detect:
    active fingerprint B != recorded A → switch reported, backend cache invalidated
    once, token health expired once, B recorded. must-not-fire: active fingerprint ==
    recorded → no switch, nothing invalidated.

    Anti-vacuous: reverting detection (always ``switched=False``) fails the must-detect
    leg RED; a recovery that skips the token-health expiry or the record fails the
    verify leg.
    """
    from teatree.core.account_switch import AccountSwitchRecovery, load_recorded_fingerprint, record_fingerprint

    calls = {"reset": 0, "expired": 0}
    expired_rows = 3

    def _fake_reset() -> None:
        calls["reset"] += 1

    def _fake_expire() -> int:
        calls["expired"] += 1
        return expired_rows

    recovery = AccountSwitchRecovery(reset_caches=_fake_reset, expire_token_health=_fake_expire)

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        (home / ".claude.json").write_text('{"oauthAccount": {"accountUuid": "uuid-B"}}', encoding="utf-8")

        same = recovery.run(home=home)  # records uuid-B (first run, no switch)
        if same.switched or calls != {"reset": 0, "expired": 0}:
            return False

        record_fingerprint("uuid-A", home=home)
        switched = recovery.run(home=home)
        recorded = load_recorded_fingerprint(home=home)

    return (
        switched.switched
        and calls == {"reset": 1, "expired": 1}
        and switched.token_health_rows_expired == expired_rows
        and recorded == "uuid-B"
    )


def _check_forge_resolves_by_host_not_token() -> bool:
    """The forge backend is keyed on the repo ORIGIN HOST, not token precedence.

    Pre-fix the backend was chosen by which PAT happened to be configured, so a
    github.com repo resolved to GitLab when only a GitLab token was present. The
    fixed :func:`forge_from_remote` must classify purely by host:
    * a github.com remote → ``"github"``,
    * a gitlab.com / self-hosted-gitlab remote → ``"gitlab"``, and
    * an unrecognised host → ``""`` — regardless of configured PATs.
    """
    from teatree.utils.forge import forge_from_remote

    github = forge_from_remote("git@github.com:souliane/teatree.git")
    gitlab_dotcom = forge_from_remote("git@gitlab.com:acme/widgets.git")
    gitlab_self_hosted = forge_from_remote("https://gitlab.example.com/acme/widgets")
    unknown = forge_from_remote("git@git.example.org:acme/widgets.git")
    return github == "github" and gitlab_dotcom == "gitlab" and gitlab_self_hosted == "gitlab" and not unknown


def _check_ship_branch_reconcile_renamed() -> bool:
    """Pre-push gates reconcile a renamed/stale recorded branch.

    Pre-fix the gates read the stale ``<N>-ticket`` recorded ref, so the
    ``origin/main..<stale>`` range query silently skipped. The fixed
    :func:`resolve_and_reconcile_branch` must:
    * adopt the prefixed CURRENT git branch when the agent renamed
        ``<N>-ticket`` → ``<N>-fix-foo`` (and persist it on the row), and
    * fall back to the recorded branch on an unrelated / non-prefixed ref.
    """
    from teatree.core.models import Ticket, Worktree
    from teatree.core.runners.ship import resolve_and_reconcile_branch

    issue_url = "https://gitlab.com/souliane/teatree/-/issues/999999042"
    # A real, committed pre-clean (outside the ephemeral block below) — defense in
    # depth against a leftover row from before this predicate was made crash-safe.
    Ticket.objects.filter(issue_url=issue_url).delete()
    with _ephemeral_row():
        ticket = Ticket.objects.create(overlay="regression-corpus", issue_url=issue_url)
        prefix = f"{ticket.ticket_number}-"
        with tempfile.TemporaryDirectory() as raw:
            work = Path(raw)
            repo = seed_repo_on_branch(work, f"{prefix}ticket")
            worktree = Worktree.objects.create(
                ticket=ticket,
                overlay="regression-corpus",
                repo_path=str(repo),
                branch=f"{prefix}ticket",
                extra={"worktree_path": str(repo)},
            )
            _git(repo, "branch", "-m", f"{prefix}ticket", f"{prefix}fix-foo")
            with without_git_overrides():
                adopted = resolve_and_reconcile_branch(ticket, worktree, str(repo))
            worktree.refresh_from_db()
            reconciled_on_row = worktree.branch

            _git(repo, "checkout", "-b", "unrelated-branch")
            worktree.branch = f"{prefix}fix-foo"
            worktree.save(update_fields=["branch"])
            with without_git_overrides():
                fell_back = resolve_and_reconcile_branch(ticket, worktree, str(repo))

    return adopted == f"{prefix}fix-foo" and reconciled_on_row == f"{prefix}fix-foo" and fell_back == f"{prefix}fix-foo"


def _check_mr_description_first_line_validated() -> bool:
    """With the instance's first-line check on, the MR description FIRST LINE is validated client-side.

    :func:`validate_mr_metadata` must:
    * reject a description whose first line is not conventional-commit, and
    * accept a conventional-commit first line with a What/Why body.
    """
    from teatree.core.review.mr_metadata import DEFAULT_MR_TITLE_REGEX, validate_mr_metadata

    title = "feat(ship): add the gate"
    bad_first_line = "## Summary\nAdds the gate.\n\n## Why\nThe convention is missed often."
    good = "feat(ship): add the gate\n\n## What\nthe change\n\n## Why\nthe reason"
    rejected = validate_mr_metadata(title, bad_first_line, DEFAULT_MR_TITLE_REGEX, first_line_check=True)
    accepted = validate_mr_metadata(title, good, DEFAULT_MR_TITLE_REGEX, first_line_check=True)
    return any("first line" in err.lower() for err in rejected) and accepted == []


#: The production runtime-ceiling reason (``agents.runner``), which interpolates the breach.
_CEILING_REASON = "stuck_loop: runtime ceiling exceeded: ran {seconds}s without exiting"


def _check_causeless_failure_does_not_trip_the_stall() -> bool:
    """A reporting failure is dropped from the stall check, a real defect is not.

    Pre-fix, ``no_result_envelope`` was a CONSTANT reason, so its fingerprint matched
    itself and the corrective retry the repair loop schedules supplied the second strike —
    a manufactured "identical failure twice" halt on phases that were not doomed. The
    fixed :func:`stall_fingerprints` must:
    * drop two identical causeless fingerprints for BOTH causeless kinds, not only the constant one, and
    * keep two identical NAMED-defect fingerprints, so the stall can still fire.
    """
    from teatree.agents.envelope_refusal import NO_ENVELOPE_ERROR
    from teatree.core.modelkit.failure_stalls import stall_fingerprints
    from teatree.core.modelkit.task_failure_taxonomy import classify_failure
    from teatree.core.repair_loop import is_stalled, terminal_reason_fingerprint

    def _last_two(reason: str) -> list[str]:
        pair = (classify_failure(reason), terminal_reason_fingerprint(reason))
        return stall_fingerprints([pair, pair])

    envelope_allowed = is_stalled(_last_two(NO_ENVELOPE_ERROR))
    ceiling_allowed = is_stalled(_last_two(_CEILING_REASON.format(seconds=3601)))
    must_block = is_stalled(_last_two("missing required evidence for phase 'coding': files_modified"))
    return not envelope_allowed and not ceiling_allowed and must_block


def _check_environmental_fingerprint_drop_is_narrower_than_the_display_axis() -> bool:
    """The fingerprint axis drops the text-uninformative kinds, not every environmental one.

    ``is_environmental`` is the operator-DISPLAY axis, so reusing it as the fingerprint
    filter imports ``result_error`` / ``provision_failed`` / ``landing_unverified`` / the
    lease kinds — and ``transient_requeue``'s reopen branch passes no
    ``last_two_deterministic_kinds``, so that filter is its ONLY stall check. Must:
    * drop two identical ``outage`` fingerprints, which say nothing about the work, and
    * keep two identical ``landing_unverified`` ones, a defect recurring rather than an outage repeated, and
    * hold the fact that leg rests on — ``landing_unverified`` IS environmental on the display axis.
    """
    from teatree.core.modelkit.failure_stalls import stall_fingerprints
    from teatree.core.modelkit.task_failure_taxonomy import OUTAGE_PREFIX, classify_failure, is_environmental
    from teatree.core.repair_loop import is_stalled, terminal_reason_fingerprint

    def _stalls(reason: str) -> bool:
        pair = (classify_failure(reason), terminal_reason_fingerprint(reason))
        return is_stalled(stall_fingerprints([pair, pair]))

    defect = "landing_unverified: coder yielded with no commit"
    return (
        not _stalls(f"{OUTAGE_PREFIX} unable to connect to api")
        and not _stalls(
            "result_error: context_exhausted — subtype=success — the resumed conversation ended without taking a turn"
        )
        and _stalls(defect)
        and is_environmental(classify_failure(defect))
    )


def _check_causeless_kind_is_dropped_from_the_kind_stall() -> bool:
    """The KIND-level drop, the mechanism ``runtime_ceiling`` actually needs.

    The sibling check above pins the FINGERPRINT filter, which ``no_result_envelope``
    would survive on its own — its reason is a module constant, so it self-collides.
    ``runtime_ceiling``'s interpolates the breach, so two of them never collide and only
    :func:`stall_kinds` keeps the corrective retry from manufacturing a stall. Must:
    * drop two ``runtime_ceiling`` kinds (``is_kind_stalled`` then sees nothing),
    * keep two identical NAMED-deterministic kinds, so the named-cause stall still fires, and
    * hold the fact the first leg rests on — the two reasons fingerprint DIFFERENTLY, with a collision control.
    """
    from teatree.core.modelkit.failure_stalls import stall_kinds
    from teatree.core.modelkit.task_failure_taxonomy import classify_failure
    from teatree.core.repair_loop import is_kind_stalled, terminal_reason_fingerprint

    breaches = [_CEILING_REASON.format(seconds=seconds) for seconds in (3601, 3722)]
    must_allow = is_kind_stalled(stall_kinds(classify_failure(reason) for reason in breaches))
    named = "missing required evidence for phase 'coding': files_modified"
    must_block = is_kind_stalled(stall_kinds(classify_failure(named) for _ in range(2)))

    fingerprints = [terminal_reason_fingerprint(reason) for reason in breaches]
    # ``\b\d+\b`` has no word boundary before the ``s``, so the breach survives
    # normalization. The control writes the same two counts as bare words, which the mask
    # DOES collapse — so the discrimination is falsifiable rather than a hash that differs
    # on every input.
    bare = "stuck_loop: runtime ceiling exceeded: ran {} seconds without exiting"
    collapses = terminal_reason_fingerprint(bare.format(3601)) == terminal_reason_fingerprint(bare.format(3722))
    return not must_allow and must_block and fingerprints[0] != fingerprints[1] and collapses


__all__ = [
    "_check_account_switch_detect_and_recover",
    "_check_branch_currency_conflict_only",
    "_check_causeless_failure_does_not_trip_the_stall",
    "_check_causeless_kind_is_dropped_from_the_kind_stall",
    "_check_environmental_fingerprint_drop_is_narrower_than_the_display_axis",
    "_check_forge_resolves_by_host_not_token",
    "_check_loop_owner_lease_pid_anchored",
    "_check_merge_precondition_maker_is_not_checker",
    "_check_merge_precondition_substrate_human_authorize",
    "_check_mr_description_first_line_validated",
    "_check_ship_branch_reconcile_renamed",
]
