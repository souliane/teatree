"""DB lease for machine-wide loop ownership.

A flock dies with its process and is invisible to any other process; a DB lease row is
queryable and reapable by expiry. Compaction-survival is NOT a "renew" mechanism: each
tick performs a fresh acquire (and the tick-owner releases on a clean exit), so a stale
lease simply expires and the next tick's CAS reclaims it — there is no long-lived
in-memory lease to renew.

Acquisition is an atomic compare-and-swap — a single conditional
``UPDATE ... WHERE (unowned OR lease expired)``. Exactly one of N
concurrent ticks wins the CAS; the losers see 0 rows updated and skip.

Deliberate exception — the ``t3-master`` row is PERSISTENT, not per-tick. The "each tick
performs a fresh acquire … a stale lease simply expires" doctrine above is exact for the
``loop-tick`` concurrency mutex, but between two ticks ``loop-tick`` rests ``owner=""``,
so ANY session running ``loops_tick`` would win the unowned CAS and do loop work. A
second well-known row, ``t3-master``, therefore holds a session-scoped claim
(``session_id`` column) that the owning session *refreshes every tick* via
``claim_ownership`` — that per-tick re-claim IS its heartbeat, so it is still
expiry-reapable (a dead owner's claim lapses after the TTL and the next session reclaims
it) with NO renew() method and NO background timer. ``t3-master`` is never released in
the tick ``finally`` (only ``loop-tick`` is); the TTL is the sole release. The CAS shape
is name-parameterized so the in-flight reactive-Slack-answer loop reuses it via
``loop-slack-answer-owner``.

``owner_pid`` makes the DB lease self-describing for eviction. ``evict_stale_owner``
uses it to distinguish a LIVE foreign claim (null or different live pid → KEEP) from a
post-compaction same-session restart (same pid → safe to evict). A null ``owner_pid`` is
treated conservatively as "owner process unknown → KEEP" (bias toward preservation).

The GLOBAL ``t3-master`` slot's liveness is PID-ANCHORED, not TTL-anchored. An owner
that is alive but BUSY past the tick TTL runs no tick, so nothing re-claims and the
lease TTL-lapses while the owner process is still alive. ``claim_ownership`` therefore
treats a non-empty ``t3-master`` owner whose ``owner_pid`` is alive as a LIVE owner —
protected past its TTL against any non-``take_over`` claim from a DIFFERENT process — so
the loop stays with the existing process and transfers ONLY on that process's
termination or an explicit ``t3 loop claim --take-over``. A same-process session-id
rotation (context compaction rotates the id but not the process) is NOT a transfer: the
lease is re-anchored to the new session id and the same process keeps the loop. The TTL
is the FALLBACK release, used only when ``owner_pid`` is null or dead. A ``loop:<name>``
PER-LOOP slot does NOT trust ``pid_alive`` past its TTL: a dead session's pid is
routinely reused / cross-namespace, so once its TTL lapses the lease is reclaimable
regardless of pid liveness (the per-tick re-claim is that session's heartbeat), while a
fresh TTL still reads live. An anonymous caller (``session_id == ""``, e.g. a Bash-tool
tick that never sees the id) never persists ownership: it runs the tick when unowned but
can never write the phantom "owned by nobody but not expired" row.
"""

from django.db import models
from django.utils import timezone

from teatree.core.managers import LoopLeaseManager


class LoopDriver(models.TextChoices):
    """What mechanism fires ticks for an owned loop slot.

    Ownership (a live ``session_id`` on the row) says WHO may run a loop;
    the driver says WHAT actually fires its ticks. A claim that registers
    under NONE of these is a stalled loop that still looks healthy — the
    ``LoopLease.driver`` invariant makes that state observable (a blank
    driver on an owned slot is DRIVERLESS, warned about loudly at claim
    time and on the statusline).

    Substrate-agnostic: detection reads the LIVE fleet-admission verdict and
    the LIVE worker flock. ``EXTERNAL`` is never auto-detected (a foreign
    scheduler is invisible to teatree); it is set only via an explicit
    ``--driver external`` override.
    """

    LOOP_RUNNER = "loop_runner"
    EXTERNAL = "external"


class LoopLease(models.Model):
    """One row per named machine-wide loop (e.g. ``loop-tick``)."""

    name = models.CharField(max_length=128, unique=True)
    owner = models.CharField(max_length=255, blank=True)
    session_id = models.CharField(max_length=255, blank=True, default="")
    owner_pid = models.IntegerField(null=True, blank=True, default=None)
    # The pid namespace ``owner_pid`` was recorded in. A pid is namespace-local,
    # so a reader in another namespace probes whatever occupies that integer there, and
    # a live worker's own lease would read as provably dead from a sibling container. Blank
    # means unattributed (a row written before this column, or an unreadable procfs),
    # which leaves the pid as the only evidence there is until the next heartbeat.
    # ``db_default`` for the same reason as ``Task.owner_pid_namespace``: identical
    # shape, same NOT NULL-with-no-DB-default column, written by the same process-identity
    # path a stale process omits.
    owner_pid_namespace = models.CharField(max_length=128, blank=True, default="", db_default="")
    acquired_at = models.DateTimeField(null=True, blank=True)
    # When this slot was last TAKEN — the durable fire anchor, distinct from the live
    # claim above. ``acquired_at`` is the claim itself and every release nulls it, so it
    # answers "is someone holding this?" and CANNOT answer "when did this slot last
    # run?". Read as the latter, a cleanly-released slot would look as if it had never
    # fired. Stamped at every acquisition, never cleared by a release.
    last_acquired_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    # The tick driver for this owned slot. Blank = DRIVERLESS: an
    # owned slot with no recorded driver looks healthy but never ticks, so the
    # blank is surfaced loudly. Detected at claim time and self-healed on every
    # heartbeat re-claim; a same-holder refresh whose detection momentarily
    # fails PRESERVES the stored value (``_driver_after``) so the heartbeat can
    # never silently wipe the registration.
    driver = models.CharField(max_length=16, blank=True, default="", choices=LoopDriver)
    # Fencing / lease-generation token (autonomous-lane redesign §5). A
    # monotonically increasing counter bumped on every CHANGE of holder
    # (failover after expiry, or a human take-over steal); a same-holder
    # per-tick refresh and a same-process self-reclaim across a compaction
    # session-id rotation both KEEP it. The current generation is
    # observable, but no git-write check consumes it yet.
    generation = models.PositiveIntegerField(default=0)

    objects = LoopLeaseManager()

    class Meta:
        db_table = "teatree_loop_lease"

    def __str__(self) -> str:
        return f"loop-lease<{self.name} owner={self.owner or '-'}>"

    @property
    def is_held(self) -> bool:
        """True iff the lease is owned and not yet expired."""
        if not self.owner or self.lease_expires_at is None:
            return False
        return self.lease_expires_at > timezone.now()
