from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast

from django.db import models, transaction
from django_fsm import FSMField, transition

from teatree.config.branch_namespace import materialized_checkout
from teatree.core.managers import WorktreeManager
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.worktree_state import WorktreeState
from teatree.core.models.ticket import Ticket
from teatree.core.models.types import WorktreeExtra, WorktreeSiblingFields, validated_worktree_extra
from teatree.utils.git_run import run_strict
from teatree.utils.postgres_secret import postgres_pass_key

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra

_CLAIM_FIELDS = ("occupied_by", "occupied_by_session", "occupied_at", "occupancy_expires_at")
_PROOF_KEYS = (
    "attested_state",
    "direct_attested_state",
    "direct_attested_at",
    "checkout_custody",
    "auto_attestation",
    "deferred_exit",
)


class WorktreeDbNameConflictError(RuntimeError):
    """Raised when another live worktree of a different ticket owns a computed db_name.

    ``db_name`` is keyed on the immutable, unique Ticket pk so a collision
    cannot arise through the normal flow; this guards a hand-built or legacy
    row from clobbering another ticket's database before ``db_import``.
    """


class WorktreeComposeProjectConflictError(RuntimeError):
    """Raised when another live worktree of a different ticket owns a computed compose project.

    ``compose_project`` is frozen on the immutable, unique Ticket pk so a
    collision cannot arise through the normal flow; this guards a hand-built,
    legacy, or backfilled row from bringing a docker stack up under a name
    another live worktree already runs (a clobber at ``docker compose up``).
    """


class Worktree(models.Model):
    State = WorktreeState

    overlay = models.CharField(max_length=255)
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="worktrees")
    if TYPE_CHECKING:
        # Django synthesises this at class-prep time, so a static checker cannot see it.
        ticket_id: int

    repo_path = models.CharField(
        max_length=500,
        help_text="Repo identifier (e.g. 'org/repo' or a short slug); an older row holds the checkout's absolute "
        "path here. The on-disk worktree path lives in extra['worktree_path'].",
    )
    branch = models.CharField(max_length=255)
    state = FSMField(max_length=32, choices=State.choices, default=State.CREATED)
    db_name = models.CharField(max_length=255, blank=True)
    # Frozen docker-compose project name (``<repo_path>-wt<ticket.pk>``). Set once
    # at provision time and never rewritten — renaming it would orphan a running
    # stack's containers. Empty before provisioning; resolved (stored-or-derived)
    # through ``worktree_env.compose_project``.
    compose_project = models.CharField(max_length=255, blank=True, default="")
    extra = models.JSONField(default=dict, blank=True)
    # Stamped on ``start_services``/``verify``/``db_refresh``; null = never started.
    last_used_at = models.DateTimeField(null=True, blank=True)
    # Stamped by ``lifecycle record-e2e-run``; a recent one keeps the worktree from every opportunistic reaper.
    last_e2e_run = models.DateTimeField(null=True, blank=True)
    # Advisory occupancy claim — WHICH agent currently holds this checkout.
    # The ``Task`` seam's dedupe stops two Tasks for one ticket+phase; it
    # does not stop two agents that already hold checkouts, and the autonomous
    # posture routinely puts a loop-minted agent and an operator-dispatched one on
    # the same path. Taken and released by ``core.worktree.occupancy``, which owns
    # every read and write of these four columns. Blank/null = unheld. The lease is
    # advisory: it refuses a SECOND requester, it never evicts the first, and no
    # code path deletes a checkout on the strength of it.
    occupied_by = models.CharField(max_length=255, blank=True, default="")
    occupied_by_session = models.CharField(max_length=255, blank=True, default="")
    occupied_at = models.DateTimeField(null=True, blank=True)
    occupancy_expires_at = models.DateTimeField(null=True, blank=True)

    objects = WorktreeManager()

    class Meta:
        db_table = "teatree_worktree"

    def __str__(self) -> str:
        return str(self.repo_path)

    def save(
        self,
        force_insert: bool = False,  # noqa: FBT001, FBT002 — Django's Model.save declares these positionally; keyword-only breaks the override.
        force_update: bool = False,  # noqa: FBT001, FBT002 — Django's Model.save declares these positionally; keyword-only breaks the override.
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        if not self.db_name:
            self.db_name = self._build_db_name()
        fields = None if update_fields is None else frozenset(update_fields)
        if not self._state.adding and (fields is None or not fields.isdisjoint({"extra", *_CLAIM_FIELDS})):
            alias = using or self._state.db
            with transaction.atomic(using=alias):
                live = type(self).objects.db_manager(alias).select_for_update().filter(pk=self.pk).first()
                if live is not None:
                    self._keep_live_ownership(live, fields)
                super().save(force_insert=force_insert, force_update=force_update, using=using, update_fields=fields)
            return
        super().save(force_insert=force_insert, force_update=force_update, using=using, update_fields=fields)

    def _keep_live_ownership(self, live: "Worktree", fields: frozenset[str] | None) -> None:
        # Claims and checkout proof change only through their locked seams; a stale row must not rewrite them.
        if fields is None or "extra" in fields:
            live_extra = live.extra or {}
            kept = {key: value for key, value in (self.extra or {}).items() if key not in _PROOF_KEYS}
            self.extra = kept | {key: live_extra[key] for key in _PROOF_KEYS if key in live_extra}
            if not self.worktree_path and (materialized := live.worktree_path):
                self.extra["worktree_path"] = materialized
        for field in _CLAIM_FIELDS:
            if fields is None or field in fields:
                setattr(self, field, getattr(live, field))

    def rename_branch(self, current: str, name: str) -> None:
        """Rename the checkout's git branch *current* to *name* and record it; git's refusal is raised."""
        run_strict(repo=self.checkout_path, args=["branch", "-m", current, name])
        self.record_branch(name)

    def record_branch(self, name: str) -> None:
        """Record *name* as this checkout's branch, and move the ticket's keys that named the earlier one."""
        earlier, self.branch = self.branch, name
        self.save(update_fields=["branch"])
        extra = self.ticket.extra or {}
        renamed = {key: name for key in ("branch", "ship_invoking_branch") if extra.get(key) == earlier}
        if renamed:
            self.ticket.merge_extra(set_keys=cast("TicketExtra", renamed))

    @property
    def worktree_path(self) -> str:
        """On-disk path to the materialised git worktree, or '' before provisioning."""
        extra = self.extra if isinstance(self.extra, dict) else {}
        return materialized_checkout(extra, self.repo_path)

    def remember_materialized_checkout(self, checkout: Path) -> bool:
        if not checkout.is_dir():
            return True
        with transaction.atomic():
            current = type(self).objects.select_for_update().get(pk=self.pk)
            if current.worktree_path:
                return True
            if not get_resolver("can_materialize_checkout")(checkout, self.pk):
                return False
            current.extra = {**(current.extra or {}), "worktree_path": str(checkout)}
            current.save(update_fields=["extra"])
            self.extra = current.extra
            return True

    def repoint_to_clone(self, *, repo_path: str, clone_path: str) -> bool:
        """Forget a recorded checkout that holds other runs and point the row at *clone_path*; only an unheld row moves.

        ``save`` restores a blanked ``worktree_path`` from the live row, so the repair writes through
        ``update``; provisioning cuts the real checkout from the clone on the ticket's next coding run.
        """
        extra = {key: value for key, value in (self.extra or {}).items() if key not in {"worktree_path", "clone_path"}}
        if clone_path:
            extra["clone_path"] = clone_path
        moved = (
            type(self)
            .objects.filter(pk=self.pk, occupied_by="")
            .update(repo_path=repo_path, extra=extra, state=self.State.CREATED)
        )
        return moved == 1

    @property
    def checkout_path(self) -> str:
        """Where the row's git commands run: its materialised worktree, else its ``repo_path``."""
        return self.worktree_path or self.repo_path

    @property
    def claims_a_path(self) -> bool:
        """A recorded worktree, or a ``repo_path`` older rows hold as an absolute path; a repo name claims none."""
        return bool(self.worktree_path) or Path(self.repo_path).is_absolute()

    @property
    def is_stale(self) -> bool:
        """True if this row claims a checkout path that no longer exists on disk."""
        return self.claims_a_path and not Path(self.checkout_path).exists()

    @property
    def checkout_unreadable(self) -> str:
        """Why the work this row stands for cannot be read here; ``""`` when it can, or none was made yet."""
        if not self.claims_a_path:
            return "" if self.state == self.State.CREATED else "no path of its checkout is recorded"
        if self.is_stale:
            return "its checkout cannot be read here"
        return "" if self.branch else "no branch is recorded for it"

    @property
    def pass_key(self) -> str:
        """Canonical, collision-free ``pass`` key for this worktree's postgres password.

        Keyed on the immutable, unique Ticket pk (NOT the derived, non-unique
        ``ticket_number``), so two tickets sharing a trailing issue number never
        share one secret entry. Ticket-scoped — the same canonical key the
        db_name uses — so a ticket's sibling repos share one database password.
        """
        return postgres_pass_key(self.ticket_id)

    @transition(field="state", source=[State.CREATED, State.PROVISIONED], target=State.PROVISIONED)
    def provision(self) -> None:
        """Schedule heavy provisioning side-effects.

        Pure transition body (BLUEPRINT §4): state + ``db_name`` here, then
        ``execute_worktree_provision`` enqueued after commit so the env
        cache, direnv + prek setup, DB import, overlay steps and health
        checks all run in a worker. Source ``[CREATED, PROVISIONED]`` makes
        re-firing idempotent — a previous worker that crashed mid-import
        can be retried without going back to CREATED.

        The ``execute_worktree_provision`` enqueue is the ``post_transition``
        receiver's job (``teatree.core.signals``), keyed on the transition
        name — the body stays free of the worktree-tasks up-edge.
        """
        self.db_name = self._build_db_name()
        # STICKY (unlike db_name, which is recomputed every provision): set the
        # compose project once and keep it for the worktree's life. An orphaned
        # db is reaped scheme-agnostically, but renaming a compose project would
        # orphan a RUNNING stack's containers — so a worktree keeps the name its
        # stack was first brought up under.
        self.compose_project = self.compose_project or self._build_compose_project()

    @transition(field="state", source=[State.PROVISIONED, State.SERVICES_UP, State.READY], target=State.SERVICES_UP)
    def start_services(self, *, services: list[str] | None = None) -> None:
        """Schedule docker compose up.

        Pure transition body (BLUEPRINT §4): record the intended services,
        then ``execute_worktree_start`` enqueued after commit drives the
        actual ``docker compose up``. Source allows re-firing from
        SERVICES_UP / READY so a partially-failed boot can be retried.

        The ``execute_worktree_start`` enqueue is the ``post_transition``
        receiver's job (``teatree.core.signals``), keyed on the transition
        name.
        """
        from django.utils import timezone

        if services is not None:
            extra = self._extra()
            extra["services"] = services
            self.extra = extra
        self.last_used_at = timezone.now()

    @transition(field="state", source=[State.SERVICES_UP], target=State.PROVISIONED)
    def start_failed(self) -> None:
        """Record that a start did not take — the row stops claiming a stack it has not got.

        ``start_services`` commits ``SERVICES_UP`` before the runner does any
        work, so the state is an INTENT until the containers exist. When the
        runner fails and the compose project is proven empty, this returns the
        row to the last state that is actually true.

        Deliberately NOT ``stop_services``: that one enqueues a
        ``docker compose down``, and firing a down on the way out of a failed
        start is the destroy-before-validate fault wearing a different hat — the
        stack this transition describes may be a healthy one the start never
        touched. Nothing is keyed to this name in
        ``teatree.core.signals._WORKTREE_TRANSITION_TASKS``, so it enqueues no
        side effect at all; it is bookkeeping, and only bookkeeping.
        """

    @transition(field="state", source=[State.SERVICES_UP, State.READY], target=State.READY)
    def verify(self, *, urls: dict[str, str] | None = None) -> None:
        """Schedule overlay health checks.

        Pure transition body (BLUEPRINT §4): record any caller-supplied
        URLs, then ``execute_worktree_verify`` enqueued after commit runs
        the overlay's health checks. Source allows re-firing from READY so
        verify can be re-run without bouncing through SERVICES_UP.

        The ``execute_worktree_verify`` enqueue is the ``post_transition``
        receiver's job (``teatree.core.signals``), keyed on the transition
        name.
        """
        from django.utils import timezone

        extra = self._extra()
        if urls:
            extra["urls"] = urls
        self.extra = extra
        self.last_used_at = timezone.now()

    @transition(field="state", source=[State.PROVISIONED, State.SERVICES_UP, State.READY], target=State.PROVISIONED)
    def db_refresh(self) -> None:
        from django.utils import timezone

        extra = self._extra()
        extra["db_refreshed_at"] = timezone.now().isoformat()
        self.extra = extra
        self.last_used_at = timezone.now()

    @transition(field="state", source=[State.SERVICES_UP, State.READY], target=State.PROVISIONED)
    def stop_services(self) -> None:
        """Schedule a reversible docker-compose-down → demote to ``provisioned``.

        Distinct from ``teardown`` (which destroys the DB + git worktree) and
        from ``db_refresh`` (which re-imports the DB). ``stop_services`` only
        brings the whole compose project DOWN — the DB, the git worktree, and
        ``extra`` are all preserved, so a later ``start_services`` is a fast
        resume, not a re-provision.

        Pure transition body (BLUEPRINT §4): the FSM advances to PROVISIONED
        here, then ``execute_worktree_stop`` enqueued after commit drives the
        actual ``docker compose down``. Source ``[SERVICES_UP, READY]`` — a
        worktree must be running to be stopped.

        The ``execute_worktree_stop`` enqueue is the ``post_transition``
        receiver's job (``teatree.core.signals``), keyed on the transition
        name.
        """

    @transition(field="state", source="*", target=State.CREATED)
    def teardown(self) -> None:
        """Schedule docker down + DB drop + git worktree removal.

        Pure transition body (BLUEPRINT §4): the FSM resets to CREATED and the
        ``post_transition`` receiver (``teatree.core.signals``) enqueues
        ``execute_worktree_teardown`` after commit. The worker runs the
        destructive cleanup (docker compose down, dropdb, ``git worktree
        remove``, branch delete) and only THEN deletes the Worktree row.

        The recovery pointers (``db_name`` / ``extra`` — which name the database to drop
        and the on-disk worktree to remove) are KEPT on the row until that cleanup
        succeeds and deletes it. Blanking them in the body would open a window between
        the state commit and the on_commit callback: a process that dies there would
        leave a CREATED row with no db_name, and nothing could reap its database and
        worktree. A CREATED row still carrying its pointers is exactly what a reaper
        needs to finish the job; ``assert_db_name_unclaimed`` already excludes CREATED
        rows, so keeping the pointers never blocks a re-provision.
        """

    def _build_db_name(self) -> str:
        ticket = self.ticket
        variant_suffix = f"_{ticket.variant}" if ticket.variant else ""
        # Keyed on the immutable, unique Ticket pk (not the derived, non-unique
        # ``ticket_number``): two tickets sharing a trailing issue number must
        # never resolve to one database. Ticket-scoped (not worktree-scoped) so a
        # ticket's sibling repos share one database, as the per-ticket env cache
        # requires.
        return f"wt_{ticket.pk}{variant_suffix}"

    def assert_db_name_unclaimed(self) -> None:
        """Fail loud if another LIVE worktree of a DIFFERENT ticket owns ``db_name``.

        Defense-in-depth guard the provision runner calls before ``db_import``:
        ``db_name`` is ticket-pk-keyed so a collision cannot arise through the
        normal flow, but a hand-built or legacy row could still clobber another
        ticket's database. CREATED rows own no database yet and are excluded.
        """
        if not self.db_name:
            return
        ticket_pk = self.ticket_id
        conflict = (
            Worktree.objects.exclude(pk=self.pk)
            .exclude(ticket_id=ticket_pk)
            .exclude(state=Worktree.State.CREATED)
            .filter(db_name=self.db_name)
            .first()
        )
        if conflict is not None:
            msg = (
                f"db_name {self.db_name!r} is owned by another live worktree "
                f"(#{conflict.pk}); refusing db_import for worktree #{self.pk} to avoid clobber."
            )
            raise WorktreeDbNameConflictError(msg)

    def _build_compose_project(self) -> str:
        ticket = self.ticket
        # Keyed on the immutable, unique Ticket pk (not the derived, non-unique
        # ``ticket_number``): two tickets sharing a trailing issue number must
        # never collide on one docker stack. Per-repo (NOT ticket-scoped) — each
        # repo runs its own compose project, unlike the ticket-shared db_name.
        return f"{self.repo_path}-wt{ticket.pk}"

    def assert_compose_project_unclaimed(self) -> None:
        """Fail loud if another LIVE worktree of a DIFFERENT ticket owns ``compose_project``.

        Defense-in-depth guard ``worktree start`` calls before ``docker compose up``:
        ``compose_project`` is ticket-pk-keyed so a collision cannot arise through
        the normal flow, but a hand-built, legacy, or backfilled row could still
        bring a stack up under a name another live worktree already runs — clobbering
        it. CREATED rows own no stack yet and are excluded.
        """
        if not self.compose_project:
            return
        ticket_pk = self.ticket_id
        conflict = (
            Worktree.objects.exclude(pk=self.pk)
            .exclude(ticket_id=ticket_pk)
            .exclude(state=Worktree.State.CREATED)
            .filter(compose_project=self.compose_project)
            .first()
        )
        if conflict is not None:
            msg = (
                f"compose project {self.compose_project!r} is owned by another live worktree "
                f"(#{conflict.pk}); refusing docker compose up for worktree #{self.pk} to avoid clobber."
            )
            raise WorktreeComposeProjectConflictError(msg)

    def get_extra(self) -> WorktreeExtra:
        return validated_worktree_extra(self.extra)

    def _extra(self) -> WorktreeExtra:
        return validated_worktree_extra(self.extra)

    def merge_extra(
        self,
        *,
        set_keys: "WorktreeExtra | None" = None,
        pop_keys: "Iterable[str] | None" = None,
        also_set: "WorktreeSiblingFields | None" = None,
    ) -> None:
        """Locked read-modify-write of ``extra``, the counterpart of :meth:`Ticket.merge_extra`.

        The keys land from different writers at different times: ``worktree_path`` from
        intake, ``services``/``ports`` from the start runner, ``provision_report`` from
        provisioning. Done as an unlocked ``self.extra = …; save(update_fields=["extra"])``
        they last-writer-clobber each other — a provision report written from a snapshot
        taken before the start runner stored its ports drops those ports, and the loss is
        invisible because each writer's own key is present.

        Same shape as the Ticket primitive: the RMW runs inside ``transaction.atomic()``
        with the row ``select_for_update``-locked and re-read from the LOCKED row rather
        than from the possibly-stale in-memory instance, which is what makes it correct.
        A merge that changes nothing issues no ``UPDATE``.

        ``also_set`` writes sibling model fields (``branch``, …) in the SAME locked
        ``UPDATE`` as ``extra``, so a caller that legitimately co-writes them keeps one
        atomic write instead of splitting into two.
        """
        with transaction.atomic():
            locked = type(self).objects.select_for_update().get(pk=self.pk)
            merged = dict(locked.extra or {})
            merged.update(set_keys or {})
            for key in pop_keys or ():
                merged.pop(key, None)
            changed_fields = [field for field, value in (also_set or {}).items() if getattr(locked, field) != value]
            for field, value in (also_set or {}).items():
                setattr(locked, field, value)
                setattr(self, field, value)
            if merged != (locked.extra or {}):
                locked.extra = merged
                changed_fields.append("extra")
            if changed_fields:
                super(Worktree, locked).save(update_fields=changed_fields)
            self.extra = merged


class WorktreeEnvOverride(models.Model):
    """User-declared env var for a worktree's env cache.

    Use ``t3 teatree env set-var KEY=VALUE`` rather than editing this table directly.
    Keys owned by core (``TICKET_DIR``, ``WT_DB_NAME`` …) are rejected at
    the CLI layer.
    """

    worktree = models.ForeignKey(Worktree, on_delete=models.CASCADE, related_name="env_overrides")
    key = models.CharField(max_length=255)
    value = models.TextField(blank=True)

    class Meta:
        db_table = "teatree_worktree_env_override"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=["worktree", "key"], name="uniq_worktree_env_key"),
        ]

    def __str__(self) -> str:
        return f"{self.worktree.pk}:{self.key}"
