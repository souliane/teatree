from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from teatree.core.modelkit.gate_registry import get_gate, get_resolver
from teatree.core.modelkit.review_state import ADMITTED_HEAD_KEY, REVIEW_WINDOW_KEY, reviewed_head
from teatree.core.models.fix_record_types import FIX_RECORD_FIELDS
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.ticket_data import TicketFacet
from teatree.core.models.types import AntiVacuityAttestation, validated_ticket_extra

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.core.models.ticket import Ticket
    from teatree.core.models.types import (
        FixRecord,
        FixRecordOverride,
        JSONObject,
        ReviewContext,
        TicketExtra,
        TicketSiblingFields,
    )

#: ``extra`` slot holding one durable agent conversation per ``Task.pk`` (``TicketExtra.pydantic_ai_threads``).
TASK_THREADS_KEY = "pydantic_ai_threads"
type PopKey = str | tuple[str, str]
type PopKeys = list[str] | list[tuple[str, str]] | list[PopKey] | tuple[PopKey, ...]


def phase_attempt_count(ticket: "TicketEvidenceModel", phase: str) -> int:
    spent = dict((ticket.extra or {}).get("phase_attempts") or {})
    return int(spent.get(phase, 0))


def recorded_anti_vacuity_attestation(ticket: "Ticket", head_sha: str = "") -> AntiVacuityAttestation:
    """Read the proof for a head, including legacy single-record tickets."""
    extra = ticket.extra or {}
    raw = extra.get("anti_vacuity_attestation") or {}
    if head_sha:
        by_head = extra.get("anti_vacuity_attestations") or {}
        if isinstance(by_head, dict) and "anti_vacuity_attestations" in extra:
            raw = by_head.get(head_sha.strip().lower()) or {}
    return AntiVacuityAttestation(
        **{key: value for key, value in raw.items() if key in AntiVacuityAttestation.__annotations__}
    )


def anti_vacuity_is_complete(attestation: AntiVacuityAttestation) -> bool:
    """Require AC coverage and a RED proof, or an explicit no-new-tests claim."""
    return not anti_vacuity_problems(attestation)


def anti_vacuity_problems(attestation: AntiVacuityAttestation) -> list[str]:
    problems: list[str] = []
    coverage = attestation.get("ac_coverage")
    if not (isinstance(coverage, str) and coverage.strip()):
        problems.append("ac_coverage must be a non-empty string")
    proven = attestation.get("proven_tests") or []
    valid_proven = isinstance(proven, list) and all(isinstance(test, str) for test in proven)
    if not valid_proven:
        problems.append("proven_tests must be a list of test ids")
    no_new_tests = attestation.get("no_new_tests")
    if no_new_tests is not None and not isinstance(no_new_tests, bool):
        problems.append("no_new_tests must be true or false")
    if not ((valid_proven and any(test.strip() for test in proven)) or no_new_tests is True):
        problems.append("missing proven_tests or no_new_tests")
    return problems


class TicketEvidenceModel(TicketFacet):
    """The durable ``extra``/``context`` evidence store — one locked read-modify-write primitive."""

    class Meta:
        abstract = True

    def _extra(self) -> "TicketExtra":
        try:
            extra_hooks = [overlay.validated_extra for overlay in get_resolver("all_overlays")().values()]
        except ImproperlyConfigured:
            extra_hooks = []
        validated_extra = next((hook for hook in extra_hooks if hook is not None), validated_ticket_extra)
        return validated_extra(self.extra)

    def consume_phase_attempt(self, phase: str, *, max_attempts: int) -> bool:
        """Spend one *phase* attempt from this ticket's budget; False once it is exhausted.

        The durable bound behind an artifact-dedup scanner. Such a scanner asks "is the
        field this phase owed still blank?" rather than "did a task run?", which is the
        only honest question — a terminal task proves an attempt happened, never that it
        delivered. It also makes an undeliverable phase re-enqueue every tick, which
        this budget bounds. The mechanism lives here; *max_attempts* is the caller's
        policy, since what counts as enough tries depends on the phase's runner, not on
        the ticket.

        Counted in ``extra["phase_attempts"]`` rather than by counting terminal ``Task``
        rows: those can come from another path, which this budget does not charge. A
        fresh key starts every ticket at zero. The budget is spent monotonically and is
        never refunded by a completion — a completion that left the artifact absent is
        what the budget bounds, so refunding on one would turn the ceiling into a
        livelock. Exhaustion is therefore terminal, not a backoff: a permanently broken
        write path is not a slow one.

        The decision and the increment share one locked row so two concurrent
        scanners cannot both read the same remaining budget; the mutation itself
        still routes through ``merge_extra``, the single ``extra`` RMW primitive.
        """
        with transaction.atomic():
            locked = type(self).objects.select_for_update().get(pk=self.pk)
            already = phase_attempt_count(locked, phase)
            if already >= max_attempts:
                return False
            self.merge_extra(merge_into_dicts={"phase_attempts": {phase: already + 1}})
            return True

    def has_task_thread(self, task_pk: int) -> bool:
        """Whether *task_pk* holds a stored conversation, read from the row rather than this instance."""
        return type(self).objects.filter(pk=self.pk, **{f"extra__{TASK_THREADS_KEY}__has_key": str(task_pk)}).exists()

    @transaction.atomic
    def pop_task_thread(self, task_pk: int) -> object | None:
        """Remove and return *task_pk*'s stored conversation, re-reading ``extra`` so a sibling's entry survives."""
        self.extra = type(self).objects.select_for_update().values_list("extra", flat=True).get(pk=self.pk)
        stored = self.extra.get(TASK_THREADS_KEY) if isinstance(self.extra, dict) else None
        threads = dict(stored) if isinstance(stored, dict) else {}
        raw = threads.pop(str(task_pk), None)
        if raw is not None:
            self.merge_extra(set_keys={TASK_THREADS_KEY: threads})
        return raw

    @staticmethod
    def _pop_extra_keys(merged: "JSONObject", keys: PopKeys | None) -> None:
        for key in keys or []:
            if isinstance(key, str):
                merged.pop(key, None)
                continue
            parent, child = key
            current = merged.get(parent)
            if not isinstance(current, dict) or child not in current:
                continue
            remaining = {name: value for name, value in current.items() if name != child}
            if remaining:
                merged[parent] = remaining
            else:
                merged.pop(parent)

    def merge_extra(
        self,
        *,
        set_keys: "TicketExtra | None" = None,
        pop_keys: "PopKeys | Callable[[Ticket], PopKeys | None] | None" = None,
        also_set: "TicketSiblingFields | None" = None,
        append_to_lists: "dict[str, list[object]] | None" = None,
        merge_into_dicts: "dict[str, JSONObject] | None" = None,
    ) -> bool:
        """Canonical locked read-modify-write of ``extra``.

        Several writers mutate shared ``extra`` JSON — ``pr_urls`` (ship
        worker), ``visual_qa`` (the pre-push gate), ``reviewed_sha`` /
        ``last_review_state`` (reviewer path). Done as an unlocked
        ``self.extra = …; self.save(update_fields=["extra"])`` they
        last-writer-clobber each other's key (the Haki-Benita
        lost-update). This is the single primitive every ``extra``
        mutation routes through, with the same shape as
        ``Session.visit_phase``: the RMW runs in ``transaction.atomic()``
        with the row ``select_for_update``-locked and **re-read from the
        locked row** (not the possibly-stale in-memory instance), so a
        concurrent writer's key survives the merge instead of being
        overwritten. The locked re-read is what makes it correct: it sees
        the other writer's committed key.

        ``also_set`` writes sibling **model fields** (``state``,
        ``repos``, ``variant``, …) in the SAME locked ``UPDATE`` as
        ``extra``. The tracker-sync paths legitimately co-write
        ``extra`` with ``state``/``repos`` in one ``save`` — routing
        them through here keeps that write atomic (no split into two
        non-atomic writes) while still going through the single locked
        primitive, so the SSOT holds with zero unlocked ``extra`` RMW
        anywhere.

        ``append_to_lists`` / ``merge_into_dicts`` extend an existing list /
        dict value read from the **locked row** rather than replacing it from a
        possibly-stale in-memory snapshot. A ``set_keys={"pr_urls": urls}`` built
        from a run-start ``extra`` clobbers a concurrent ship's freshly-appended
        URL (the whole list is overwritten); ``append_to_lists={"pr_urls":[url]}``
        appends only the new item to whatever the locked re-read holds, so the
        concurrent writer's entry survives. Items already present are not
        duplicated. ``merge_into_dicts`` replaces a legacy scalar string with
        the new mapping inside the same lock; other shapes keep their existing
        conversion or validation behaviour.

        A callable ``pop_keys`` chooses keys from the locked ticket or returns ``None`` to cancel the merge.
        The return value reports whether the merge wrote a change.

        A merge that changes nothing issues no ``UPDATE``. Re-stamping a value the
        row already holds is what a replaying caller does — the review sweep
        re-stamps every closed reviewer ticket's ``reviewed_sha`` on every tick —
        and each such write would only store the bytes already there. Whether the
        merge is a no-op is only knowable from the locked re-read, so the lock is
        still taken; the write it was taken for is not.
        """
        with transaction.atomic():
            locked = type(self).objects.select_for_update().get(pk=self.pk)
            if callable(pop_keys):
                pop_keys = pop_keys(cast("Ticket", locked))
                if pop_keys is None:
                    return False
            merged = dict(locked.extra or {})
            if set_keys:
                merged.update(set_keys)
            for key, items in (append_to_lists or {}).items():
                existing = list(merged.get(key) or [])
                existing.extend(item for item in items if item not in existing)
                merged[key] = existing
            for key, entries in (merge_into_dicts or {}).items():
                current = merged.get(key)
                base = {} if isinstance(current, str) else dict(current or {})
                base.update(entries)
                merged[key] = base
            self._pop_extra_keys(merged, pop_keys)
            unchanged = locked.extra == merged and all(
                getattr(locked, field) == value for field, value in (also_set or {}).items()
            )
            # Only the forge's merge clears a refusal: a board-only move to DELIVERED is no merge.
            forge_merged = cast("Ticket", self).State.MERGED
            lands = (also_set or {}).get("state") == forge_merged and locked.state != forge_merged
            self.extra = merged
            for field, value in (also_set or {}).items():
                setattr(self, field, value)
            if unchanged:
                return False
            type(self).objects.filter(pk=self.pk).update(extra=merged, **(also_set or {}))
            if lands:
                # A bulk UPDATE fires no signal, so a sync that lands the ticket closes its merge refusal here.
                KnownIssue.objects.settle_merge_refusal(self.pk)
                get_resolver("retire_open_tasks")(self.pk, at="sync landing")
            return True

    def rearm_review_at(self, head_sha: str) -> None:
        """Aim this reviewer ticket at *head_sha*; a review an older head earned does not carry over."""
        if head_sha and reviewed_head(self.extra) != head_sha:
            attempt_model = apps.get_model("core", "TaskAttempt")
            last_attempt = (
                attempt_model.objects.filter(task__ticket_id=self.pk)
                .order_by("-pk")
                .values_list("pk", flat=True)
                .first()
                or 0
            )
            self.merge_extra(
                set_keys={"reviewed_sha": head_sha, REVIEW_WINDOW_KEY: last_attempt},
                pop_keys=["last_review_state", "discharged_sha"],
            )

    def admit_review_at(self, head_sha: str) -> None:
        """Aim this reviewer ticket at *head_sha* and record it as the head its admitted review goes on at."""
        self.rearm_review_at(head_sha)
        if head_sha:
            self.merge_extra(set_keys={ADMITTED_HEAD_KEY: head_sha})

    def bind_review_head(self, head_sha: str) -> None:
        """Point the review at the head its verdict landed on, keeping the review state that verdict earned."""
        self.merge_extra(set_keys={"reviewed_sha": head_sha})

    def record_fix_record(self, record: "FixRecord") -> None:
        """Stamp the fix-ticket Definition-of-Done record the DoD gate reads.

        Only the declared :data:`FIX_RECORD_FIELDS` are stored, stripped — a stray key
        the agent tacked on never rides into ``extra``. Written through the canonical
        locked ``merge_extra`` primitive so a concurrent ``extra`` writer's key survives.
        Callers validate first (``fix_record_missing_fields``); this method persists.
        """
        stored = cast("FixRecord", {field: str(record.get(field, "")).strip() for field in FIX_RECORD_FIELDS})
        self.merge_extra(set_keys={"fix_record": stored})

    def record_fix_record_override(self, reason: str) -> None:
        """Stamp the audited EXCEPTION for a fix the kind heuristic mis-classifies.

        Self-authored, which is why it is the exception and the agent's
        ``fix_record`` envelope member is the route.
        """
        override: FixRecordOverride = {"reason": reason}
        self.merge_extra(set_keys={"fix_record_override": override})

    def record_review_context(self, work_item: str, documents: list[str], analysis: str) -> None:
        """Stamp durable evidence the referenced context was retrieved + analyzed.

        Reviewing carries the same responsibility as implementing: the
        ``-> reviewing`` deep-retrieval gate (``teatree.core.gates.review_context_gate``)
        reads this to refuse a verdict formed from the diff alone. ``work_item``
        is the fetched ticket / work-item source, ``documents`` the downloaded
        references, ``analysis`` how the implementation was checked against the
        specified requirements. Written through the canonical locked
        ``merge_extra`` primitive so a concurrent ``extra`` writer's key
        survives; the timestamp is UTC ISO.
        """
        context: ReviewContext = {
            "work_item": work_item,
            "documents": list(documents),
            "analysis": analysis,
            "at": timezone.now().isoformat(),
        }
        self.merge_extra(set_keys={"review_context": context})

    def record_anti_vacuity_attestation(
        self,
        head_sha: str,
        ac_coverage: str,
        proven_tests: list[str],
        *,
        no_new_tests: bool = False,
    ) -> None:
        """Stamp the SHA-bound anti-vacuity attestation backing review-request/merge.

        ``head_sha`` binds the attestation to the exact tree the maker
        self-reviewed; the anti-vacuity gate (``teatree.core.gates.anti_vacuity_gate``)
        drops it when the live head moves. ``ac_coverage`` records how the diff
        was mapped to the acceptance criteria. ``proven_tests`` lists every new
        regression test proven anti-vacuous (revert fix -> RED); ``no_new_tests``
        is the explicit "this diff adds no new regression test" claim so an
        empty ``proven_tests`` can never silently pass. Written through the
        canonical locked ``merge_extra`` primitive so a concurrent ``extra``
        writer's key survives; the timestamp is UTC ISO.
        """
        attestation: AntiVacuityAttestation = {
            "head_sha": head_sha.strip().lower(),
            "ac_coverage": ac_coverage,
            "proven_tests": list(proven_tests),
            "no_new_tests": no_new_tests,
            "at": timezone.now().isoformat(),
        }
        with transaction.atomic():
            locked = type(self).objects.select_for_update().get(pk=self.pk)
            previous = (locked.extra or {}).get("anti_vacuity_attestation") or {}
            by_head: dict[str, AntiVacuityAttestation] = {}
            if isinstance(previous, dict) and "anti_vacuity_attestations" not in (locked.extra or {}):
                previous_sha = str(previous.get("head_sha") or "").strip().lower()
                if previous_sha:
                    by_head[previous_sha] = cast("AntiVacuityAttestation", previous)
            by_head[attestation["head_sha"]] = attestation
            self.merge_extra(
                set_keys={"anti_vacuity_attestation": attestation},
                merge_into_dicts={"anti_vacuity_attestations": cast("JSONObject", by_head)},
            )

    def carry_anti_vacuity_attestation(self, old_head: str, new_head: str) -> bool:
        """Re-attest *new_head* with the complete attestation bound to *old_head*; ``False`` when none is."""
        attested = recorded_anti_vacuity_attestation(cast("Ticket", self), old_head)
        if attested.get("head_sha") != old_head.strip().lower() or not anti_vacuity_is_complete(attested):
            return False
        self.record_anti_vacuity_attestation(
            new_head,
            attested.get("ac_coverage") or "",
            attested.get("proven_tests") or [],
            no_new_tests=attested.get("no_new_tests") is True,
        )
        return True

    def review_context_satisfied(self) -> bool:
        """Whether the ``-> reviewing`` deep-retrieval precondition is met.

        An FSM ``condition`` on ``review()``: the ``TESTED -> SELF_REVIEWED``
        transition is mechanically refused (``TransitionNotAllowed``) when
        no complete ``review_context`` artifact is recorded — so a verdict from
        the diff alone cannot advance the FSM regardless of entry path.
        """
        return bool(get_gate("review_context_satisfied")(self))

    def append_context(self, entry: str) -> str:
        r"""Append a timestamped block to the durable per-ticket knowledge store.

        ``context`` is append-only: parallel sessions on the same ticket each
        add their own ``\n\n[YYYY-MM-DD HH:MM] …`` block rather than
        overwriting, so a later session never loses an earlier one's note
        (open question 2 — append-only with timestamp prefixes). Returns the
        full updated context. Refuses a blank entry — an empty note carries no
        durable knowledge and would just add noise.
        """
        text = entry.strip()
        if not text:
            msg = "context entry is empty"
            raise ValueError(msg)
        stamp = timezone.localtime().strftime("%Y-%m-%d %H:%M")
        with transaction.atomic():
            locked = type(self).objects.select_for_update().get(pk=self.pk)
            updated = f"{locked.context}\n\n[{stamp}] {text}"
            self.context = updated
            type(self).objects.filter(pk=self.pk).update(context=updated)
        return updated
