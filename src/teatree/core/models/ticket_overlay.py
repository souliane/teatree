from collections.abc import Iterable
from typing import Self, override

from django.db import models, router

from teatree.core.modelkit.due_date import DUE_KEYS, is_due_now
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.models.operator_identity import canonical_operator_key
from teatree.core.models.ticket_data import TicketFacet
from teatree.utils.forge import forge_from_remote
from teatree.utils.url_slug import is_synthetic_loop_umbrella_url


class TicketOverlayModel(TicketFacet):
    """Ticket attribution, kept from being overwritten on an unrelated save, and whether the ticket is expedited."""

    requested_by = models.CharField(max_length=180, blank=True, default="", db_index=True)

    class Meta:
        abstract = True

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._loaded_due = _due_keys(self.__dict__.get("extra"))

    @override
    def refresh_from_db(
        self,
        using: str | None = None,
        fields: Iterable[str] | None = None,
        from_queryset: models.QuerySet[Self] | None = None,
    ) -> None:
        fields = None if fields is None else list(fields)
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if fields is None or "extra" in fields:
            self._loaded_due = _due_keys(self.__dict__.get("extra"))

    @property
    def due_now(self) -> bool:
        """Its due date has come and its work is not finished; it only orders work (``modelkit.due_date``)."""
        return is_due_now(self)

    @override
    def save(
        self,
        force_insert: bool = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        preserve = set()
        if update_fields is not None:
            update_fields = frozenset(update_fields)
        elif not self._state.adding and not force_insert:
            preserve.add("requested_by")
            self._keep_the_stored_due_date()
            update_fields = frozenset(
                field.name
                for field in self._meta.concrete_fields
                if not field.primary_key and field.name not in preserve
            )
        using = using or router.db_for_write(type(self), instance=self)
        super().save(force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields)
        if preserve:
            self.refresh_from_db(using=using, fields=preserve)

    def _keep_the_stored_due_date(self) -> None:
        """A whole-row save that left the due date as it was read keeps the one stored since, an expedite's included."""
        extra = self.extra if isinstance(self.extra, dict) else {}
        if _due_keys(extra) != self._loaded_due:
            return
        stored = type(self).objects.filter(pk=self.pk).values_list("extra", flat=True).first()
        self.extra = {**{key: value for key, value in extra.items() if key not in DUE_KEYS}, **dict(_due_keys(stored))}

    def record_requester(self, key: str) -> bool:
        return self._swap_requester(canonical_operator_key(key), models.Q(requested_by=""))

    def record_assigner(self, handle: str) -> bool:
        """Who assigned the issue is asked first, over its author on the same forge; a chat requester stays."""
        if not (forge := forge_from_remote(self.issue_url)):
            return False
        replaceable = models.Q(requested_by="") | models.Q(requested_by__startswith=f"{forge}:")
        return self._swap_requester(canonical_operator_key(f"{forge}:{handle}"), replaceable)

    def _swap_requester(self, canonical: str, replaceable: models.Q) -> bool:
        if self.pk is None:
            return False
        rows = type(self).objects.filter(replaceable, pk=self.pk).exclude(requested_by=canonical)
        if updated := rows.update(requested_by=canonical):
            self.requested_by = canonical
        return bool(updated)

    def _infer_overlay(self) -> str:
        """Derive overlay name from ``issue_url`` (see ``infer_overlay_for_url``)."""
        return str(get_resolver("infer_overlay_for_url")(self.issue_url))

    @staticmethod
    def creation_overlay(scope_overlay: str) -> str:
        return scope_overlay or str(get_resolver("running_checkout_overlay")())

    def would_apply_inferred_overlay(self, inferred: str) -> bool:
        return bool(inferred and inferred != self.overlay and not is_synthetic_loop_umbrella_url(self.issue_url))

    def apply_inferred_overlay(self, inferred: str) -> bool:
        """Persist ``inferred`` overlay on a conclusive change (True when changed).

        A blank inference never blanks out a manually-set attribution.
        """
        if not self.would_apply_inferred_overlay(inferred):
            return False
        self.overlay = inferred
        type(self).objects.filter(pk=self.pk).update(overlay=inferred)
        return True

    def reconcile_overlay(self) -> bool:
        """Re-infer ``overlay`` from ``issue_url`` and persist a correction."""
        return self.apply_inferred_overlay(self._infer_overlay())

    def has_dispatchable_overlay(self) -> bool:
        """False only for a non-empty overlay that no longer resolves."""
        return not (self.overlay and get_resolver("resolve_overlay_name")(self.overlay) is None)


def _due_keys(extra: object) -> tuple[tuple[str, object], ...]:
    return tuple((key, extra[key]) for key in DUE_KEYS if key in extra) if isinstance(extra, dict) else ()
