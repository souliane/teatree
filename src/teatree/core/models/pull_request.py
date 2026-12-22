import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, ClassVar, cast
from urllib.parse import urlsplit

from django.apps import apps
from django.db import models, router, transaction
from django.db.models.functions import Coalesce, Least
from django.utils import timezone
from django_fsm import FSMField, transition

from teatree.core.models.carrier_freeze import an_author_ticket_rides_in
from teatree.core.models.merge_void import MergeVoid
from teatree.url_classify import repo_and_iid
from teatree.utils.pr_branch_index import records_pr_url
from teatree.utils.pr_ref import PrRef, project_key
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from teatree.core.models.ticket import Ticket
    from teatree.core.models.types import JSONObject

logger = logging.getLogger(__name__)


def _pull_request_start_expression() -> models.Expression:
    task = apps.get_model("core", "Task")
    transition_row = apps.get_model("core", "TicketTransition")
    first_admission = (
        task.objects.filter(ticket_id=models.OuterRef("ticket_id"))
        .filter(admitted_at__isnull=False)
        .order_by("admitted_at", "pk")
        .values("admitted_at")[:1]
    )
    first_transition = (
        transition_row.objects.filter(ticket_id=models.OuterRef("ticket_id"))
        .order_by("created_at", "pk")
        .values("created_at")[:1]
    )
    first_creation = (
        PullRequest.objects.filter(ticket_id=models.OuterRef("ticket_id"), create_verified_at__isnull=False)
        .order_by("create_verified_at", "pk")
        .values("create_verified_at")[:1]
    )
    created = models.Subquery(first_creation)
    start = Coalesce(
        models.Subquery(first_admission),
        models.Subquery(first_transition),
        created,
        output_field=models.DateTimeField(),
    )
    # Creation bounds a renewed admission stamp that is later than the pull request.
    return Least(start, Coalesce(created, start), output_field=models.DateTimeField())


#: One ship cadence: a merge request silent for longer is polled again, so a lost event costs one cadence at most.
PIPELINE_EVIDENCE_WINDOW = timedelta(minutes=15)

_PIPELINE_STAMPS = "pipeline_delivered_at"


def _merge_is_voided(row: object) -> bool:
    pr = cast("PullRequest", row)
    using = router.db_for_read(MergeVoid, instance=pr)
    return pr_ref_from_url(pr.url) in MergeVoid.objects.voided_refs(using=using)


class PullRequestQuerySet(models.QuerySet):
    def for_pr(self, *, slug: str, pr_id: int) -> "models.QuerySet":
        """Every row for *(slug, pr_id)*, matching the slug case-INSENSITIVELY.

        A forge slug is case-insensitive, so a row recorded as ``Owner/Repo``
        names the very PR an ``owner/repo`` merge just landed. Matching it
        exactly marks zero rows and resolves no ticket, which is indistinguishable
        from "this PR has no records" — the same reason the §15 sibling supersede
        and the merge-quality gate both resolve slugs with ``__iexact``.
        """
        return self.filter(repo__iexact=slug, iid=str(pr_id))

    def of_request(self, ref: PrRef) -> "models.QuerySet":
        """The rows of the request *ref* names: :meth:`PrRef.same_pr` against each row's own address, host included."""
        rows = (
            self.filter(iid=str(ref.pr_id))
            if ref.host_kind == "gitlab"
            else self.for_pr(slug=ref.slug, pr_id=ref.pr_id)
        )
        project = project_key(ref.slug)
        return rows.filter(
            pk__in=[
                pk
                for pk, repo, url in rows.values_list("pk", "repo", "url")
                if project_key(repo) == project and ((own := pr_ref_from_url(url)) is None or own.same_pr(ref))
            ]
        )

    def delivery_tracked(self, *, slug: str, pr_id: int, pr_url: str = "") -> bool:
        """Whether the factory delivers the request: an author ticket in any overlay records it, or rides in it."""
        ref = pr_ref_from_url(pr_url) or PrRef(slug=slug, pr_id=pr_id, host_kind="")
        authors = self._tickets_with_extra().filter(role="author")
        return (
            self.delivered().of_request(ref).exists()
            or self._first_naming(authors, slug=slug, pr_id=pr_id, pr_url=pr_url) is not None
            or an_author_ticket_rides_in(ref)
        )

    def owning_ticket(self, *, slug: str, pr_id: int, pr_url: str = "", overlay: str | None = None) -> "Ticket | None":
        """The delivery ticket that owns *(slug, pr_id)*, or ``None``.

        The FK is authoritative. The JSON fallback covers a PR with no row —
        one opened outside the pipeline, or opened before the row write existed —
        and reads EVERY store a ticket records its own PRs in, because a resolver
        that reads one store while the writer fills another resolves nothing: the
        keystone then has no FSM to advance and a merge lands with the board
        unmoved. A ticket whose ``issue_url`` merely equals the PR url is
        never the owner — that shape is the reviewer-role ticket, which carries no
        delivery lease.
        """
        wanted = pr_ref_from_url(pr_url) or PrRef(slug=slug, pr_id=pr_id, host_kind="")
        rows = self if overlay is None else self.filter(ticket__overlay=overlay)
        if (recorded := rows.recording_rows(wanted).first()) is not None:
            return recorded.ticket
        candidates = (
            self._tickets_with_extra() if overlay is None else self._tickets_with_extra().filter(overlay=overlay)
        )
        return self._first_naming(candidates, slug=slug, pr_id=pr_id, pr_url=pr_url)

    def recording_rows(self, ref: PrRef) -> "models.QuerySet":
        """The rows recording *ref* at their own address, host included, newest first and with their ticket."""
        return self.of_request(ref).select_related("ticket").order_by("-id")

    def recorded_row(self, url: str) -> "PullRequest | None":
        """The newest row recording the request *url* names, at its own address; ``None`` when *url* names none."""
        ref = pr_ref_from_url(url)
        return self.recording_rows(ref).first() if ref is not None else None

    def legacy_owning_overlays(self, *, pr_id: int, host_kind: str) -> set[str]:
        """Possible owner overlays when only a forge and merge request number are known."""
        return {
            ticket.overlay
            for ticket in self._tickets_with_extra().only("extra", "overlay").iterator()
            if any(
                (ref := pr_ref_from_url(url)) is not None and ref.pr_id == pr_id and ref.host_kind == host_kind
                for url in self.recorded_pr_urls(ticket.extra)
            )
        }

    def recorded_pr_url(self, *, slug: str, pr_id: int, host_kind: str) -> str:
        """Return the recorded URL for this PR, preserving its actual forge host.

        Two forges can carry the same path and number, so the host is part of what a record says:
        the records answer only when they all sit on one host, and records on two hosts name none
        rather than the first one found.
        """
        recorded = [str(url) for url in self.for_pr(slug=slug, pr_id=pr_id).values_list("url", flat=True)]
        if not recorded:
            tickets = self._tickets_with_extra().only("extra")
            recorded = [url for ticket in tickets.iterator() for url in self.recorded_pr_urls(ticket.extra)]
        candidates = [
            url
            for url in recorded
            if (ref := pr_ref_from_url(url)) is not None
            and ref.slug.casefold() == slug.casefold()
            and ref.pr_id == pr_id
            and ref.host_kind == host_kind
        ]
        hosts = {(urlsplit(url).hostname or "").lower() for url in candidates}
        return candidates[0] if len(hosts) == 1 else ""

    @staticmethod
    def _names_pr(key: str, *, slug: str, pr_id: int, pr_url: str) -> bool:
        """True iff the recorded url *key* is this PR.

        Keyed on the PARSED ``(slug, pr_id)`` as well as the literal url, because
        the callers that most need this arm — the merge keystone and the CLEAR
        backfill — hold only that pair: a ``MergeClear`` carries no PR url.
        """
        if pr_url and key == pr_url:
            return True
        ref = repo_and_iid(key)
        return ref is not None and ref[0].casefold() == slug.casefold() and ref[1] == pr_id

    @staticmethod
    def _tickets_with_extra() -> "models.QuerySet[Ticket]":
        from teatree.core.models.ticket import Ticket

        return Ticket.objects.exclude(extra={})

    @staticmethod
    def recorded_pr_urls(extra: "JSONObject | None") -> list[str]:
        """Every PR url a ticket's own ``extra`` names, across all three stores.

        ``prs`` is the forge-sync map (url → payload); ``pr_urls`` is the flat list
        and ``pr_url_by_branch`` the per-branch index, both written by the ship
        pipeline the moment it opens a PR. All three are read together so which
        writer ran never decides whether the PR is attributable.
        """
        if not isinstance(extra, dict):
            return []
        urls: list[str] = []
        synced = extra.get("prs")
        if isinstance(synced, dict):
            urls.extend(key for key in synced if isinstance(key, str))
        by_branch = extra.get("pr_url_by_branch")
        if isinstance(by_branch, dict):
            urls.extend(value for value in by_branch.values() if isinstance(value, str))
        recorded = extra.get("pr_urls")
        if isinstance(recorded, list):
            urls.extend(item for item in recorded if isinstance(item, str))
        return urls

    @classmethod
    def _first_naming(
        cls, candidates: "models.QuerySet[Ticket]", *, slug: str, pr_id: int, pr_url: str
    ) -> "Ticket | None":
        for ticket in candidates.only("issue_url", "extra", "id"):
            urls = cls.recorded_pr_urls(ticket.extra)
            if any(cls._names_pr(url, slug=slug, pr_id=pr_id, pr_url=pr_url) for url in urls):
                return ticket
        return None

    def record_opened(self, *, ticket: "Ticket", url: str, overlay: str = "") -> "PullRequest | None":
        """Persist the arbiter row for a PR *ticket* just opened; ``None`` if *url* names none.

        ``PullRequest`` is the PR-facts arbiter every merge-time consumer resolves
        through — the keystone's ticket adoption, the board reconcile's merged-row rule,
        the merge-evidence gate. The tick-time open-PR reconciler alone would miss a PR
        that opened and merged between two ticks. The row is written by the path that
        opens the PR, where the ticket is already in hand.

        Idempotent on the PR url (its unique key), so a ship retry reuses the row.
        ``create_verification`` is stamped CONFIRMED because the ship path persists
        only after its verify-by-re-read confirmed the PR is live.
        """
        ref = repo_and_iid(url)
        if ref is None:
            return None
        row, _ = self.get_or_create(
            url=url,
            defaults={
                "ticket": ticket,
                "overlay": overlay or ticket.overlay,
                "repo": ref[0],
                "iid": str(ref[1]),
                "create_verification": PullRequest.CreateVerification.CONFIRMED,
                "create_verified_at": timezone.now(),
            },
        )
        return row

    def record_forge_merge(self, *, slug: str, pr_id: int, host: str = "") -> int:
        """Transition every live row for *(slug, pr_id)*, on forge *host* when given, to MERGED; return the count.

        A landed merge is the authoritative moment a PR becomes merged — the open-PR
        scanner never observes a PR that merged between two of its ticks. Called from
        :func:`teatree.core.merge.post_hook.record_pr_landed`, the merge chokepoint
        every route crosses, so the keystone's own post-hook call finds the rows already
        settled and marks zero.
        """
        landed = PrRef(slug=slug, pr_id=pr_id, host_kind="", host=host)
        if landed in MergeVoid.objects.voided_refs():
            return 0
        return sum(int(self.settle_forge_state(row, "merged")) for row in self.live().of_request(landed))

    def live(self) -> "PullRequestQuerySet":
        """Rows that still evidence an attempt in flight — neither landed nor abandoned.

        The ONE definition of "this ticket has an open PR", shared by every liveness
        reader (the intake-budget release rules and its doctor alarm). MERGED and
        CLOSED are both settled: the first succeeded, the second was given up on, and
        neither is a reason to keep holding an in-flight budget slot.
        """
        return self.exclude(state__in=PullRequest.SETTLED_STATES)

    def open_of(self, ticket: "Ticket | models.OuterRef") -> "PullRequestQuerySet":
        """*ticket*'s open merge requests: its live rows, so a merge request it is keyed on counts only by its row."""
        return self.live().filter(ticket=ticket)

    def awaiting_review_request(self) -> "PullRequestQuerySet":
        return self.live().filter(review_requested_at__isnull=True)

    def delivered(self, urls: "Iterable[str] | None" = None) -> "PullRequestQuerySet":
        """The rows an author ticket delivers, only those of *urls* when given."""
        rows = self.filter(ticket__role="author")
        return rows if urls is None else rows.filter(url__in=list(urls))

    def own_live(self, *, slug: str, pr_id: int) -> "PullRequestQuerySet":
        """The live rows of *(slug, pr_id)* an author ticket delivers: an open merge request authored here."""
        return self.live().delivered().for_pr(slug=slug, pr_id=pr_id)

    def own_live_for_branch(self, *, slug: str, branch: str) -> "PullRequest | None":
        """The open merge request an author ticket delivers from *branch* of *slug*, as its ship recorded it."""
        for row in self.live().delivered().filter(repo__iexact=slug).select_related("ticket"):
            by_branch = (row.ticket.extra or {}).get("pr_url_by_branch")
            if records_pr_url(by_branch, branch, row.url):
                return row
        return None

    def record_pipeline_delivery(self, *, slug: str, pr_id: int, at: "datetime | None" = None) -> None:
        stamp = (at or timezone.now()).isoformat()
        for row in self.own_live(slug=slug, pr_id=pr_id).select_related("ticket"):
            row.ticket.merge_extra(merge_into_dicts={_PIPELINE_STAMPS: {row.url: stamp}})

    def pipeline_poll_stands_down(self, *, slug: str, pr_id: int, last_read: datetime) -> bool:
        """A pipeline event arrived recently for the merge request, and none since its *last_read*."""
        rows = self.own_live(slug=slug, pr_id=pr_id).select_related("ticket")
        delivered = [at for row in rows if (at := self._pipeline_delivered_at(row)) is not None]
        if not delivered:
            return False
        latest = max(delivered)
        return timezone.now() - latest <= PIPELINE_EVIDENCE_WINDOW and latest <= last_read

    @staticmethod
    def _pipeline_delivered_at(row: "PullRequest") -> datetime | None:
        stamps = (row.ticket.extra or {}).get(_PIPELINE_STAMPS)
        stamp = stamps.get(row.url) if isinstance(stamps, dict) else None
        return datetime.fromisoformat(stamp) if isinstance(stamp, str) else None

    def approval_followed(self) -> "PullRequestQuerySet":
        """Rows whose forge approval the approval poller follows."""
        followed = (PullRequest.State.OPEN, PullRequest.State.REVIEW_REQUESTED, PullRequest.State.APPROVED)
        return self.filter(state__in=followed)

    def with_flow_stamps(self) -> "PullRequestQuerySet":
        merge = (
            apps.get_model("core", "TicketTransition")
            .objects.merge_entries()
            .filter(ticket_id=models.OuterRef("ticket_id"))
        )
        return self.annotate(
            flow_started_at=_pull_request_start_expression(),
            flow_merged_at=models.Subquery(merge.order_by("-created_at", "-pk").values("created_at")[:1]),
        )

    def reconcile_forge_states(self, *, read_state: "Callable[[str], str]", dry_run: bool = False) -> int:
        """Settle every live row in this queryset against *read_state*; return the count moved.

        With *dry_run* nothing is written and the count is the rows that would move.

        The convergence pass for rows the ledger got wrong. A row only ever learns its
        PR landed from whoever wrote it, so one merged out of band — by a hand-run
        merge, or by a route that predates the chokepoint recorder — reads ``open``
        forever, and the liveness readers built on it (the intake release rule and its
        doctor alarm) then both answer wrong about the same PR.

        Scoped by the caller's queryset, so the cost is the caller's to bound. Settled
        rows are skipped (:meth:`live`), which makes the pass self-limiting: MERGED and
        CLOSED are terminal, so each run shrinks the set it will probe next time.
        Per-row isolation — a reader that raises on one row is UNKNOWN for that row
        alone and never aborts the rest.
        """
        settled = 0
        for row in self.live().order_by("pk"):
            try:
                live_state = read_state(row.url)
            except Exception:
                logger.exception("could not read the live forge state of %s — leaving the row unsettled", row.url)
                continue
            settled += int(self.settle_forge_state(row, live_state, dry_run=dry_run))
        return settled

    @staticmethod
    def settle_forge_state(row: "PullRequest", live_state: str, *, dry_run: bool = False) -> bool:
        """Record a live forge verdict on *row*; ``True`` when the row moved.

        The forge is the authority on whether a PR is still live, and every caller that
        pays for that read (the teardown gate re-reads each non-MERGED row) would
        otherwise discard the answer and leave a PR closed without merging OPEN on the
        dashboard. Only the two TERMINAL verdicts settle a row. ``open`` is not news,
        and ``unknown`` is the fail-open value every reader maps an auth error, a
        network failure or an unparsable payload to — settling on it would let a
        transient outage mark live PRs closed.
        """
        settle = {"merged": PullRequest.State.MERGED, "closed": PullRequest.State.CLOSED}.get(str(live_state))
        if settle is None or row.state in PullRequest.SETTLED_STATES:
            return False
        using = router.db_for_write(PullRequest, instance=row)
        with transaction.atomic(using=using):
            current = (
                PullRequest.objects.using(using)
                .select_for_update()
                .filter(
                    pk=row.pk,
                    state=row.state,
                    url=row.url,
                    repo=row.repo,
                    iid=row.iid,
                    overlay=row.overlay,
                    ticket_id=row.ticket_id,
                )
                .first()
            )
            if current is None or _merge_is_voided(current):
                return False
            if dry_run:
                return True
            if settle is PullRequest.State.MERGED:
                current.mark_merged()
            else:
                current.mark_closed()
            current.save(update_fields=["state"])
            row.state = current.state
            return True


PullRequestManager = models.Manager.from_queryset(PullRequestQuerySet)


class PullRequest(models.Model):
    """The system of record for a ticket's pull requests — the PR-facts ARBITER.

    A ``PullRequest`` row (its FSM ``state`` in particular) is the AUTHORITY for
    PR facts. ``Ticket.extra['prs']`` (see ``PREntrySerialized``) is a
    DENORMALIZED SYNC CACHE: a JSON snapshot the dashboard read-model consumes,
    kept in step with these rows but never co-equal with them. When the two
    disagree the row wins; a stale ``extra['prs']`` entry is a cache-refresh gap,
    not a rival source of truth. Read-path unification of the two stores is
    deferred — this declaration records the arbiter so the ambiguity is at least
    documented in the interim.
    """

    class State(models.TextChoices):
        OPEN = "open", "Open"
        REVIEW_REQUESTED = "review_requested", "Review requested"
        APPROVED = "approved", "Approved"
        MERGED = "merged", "Merged"
        #: Closed on the forge without merging — terminal, and NOT merged. Without it an
        #: abandoned PR would look like live work, and the teardown gate would re-probe
        #: the forge for it on every pass.
        CLOSED = "closed", "Closed"

    class CreateVerification(models.TextChoices):
        """Whether a row's forge PR was verify-by-re-read confirmed at creation.

        A ``create_pr`` returning a URL is not proof the PR is actually live —
        an eventual-consistency race, a mis-resolved cross-project mirror, or a
        ``glab`` exit-0 no-op can all produce a URL for a PR that a fresh
        GET does not find. A row is only persisted once an independent re-read
        CONFIRMED the PR exists, so ``CONFIRMED`` is the standing invariant for a
        real row; ``PENDING`` is the pre-verify default (legacy rows / mid-write).
        """

        PENDING = "pending", "Pending"
        CONFIRMED = "confirmed", "Confirmed"

    SETTLED_STATES: ClassVar[frozenset[str]] = frozenset({State.MERGED, State.CLOSED})

    ticket = models.ForeignKey("core.Ticket", on_delete=models.CASCADE, related_name="pull_requests")
    if TYPE_CHECKING:
        # Django synthesises these at class-prep time, so a static checker cannot see them.
        ticket_id: int

        def get_state_display(self) -> str: ...

    overlay = models.CharField(max_length=255, blank=True)
    url = models.URLField(max_length=500)
    repo = models.CharField(max_length=255)
    iid = models.CharField(max_length=50)
    slack_url = models.URLField(max_length=500, blank=True)
    review_requested_at = models.DateTimeField(null=True, blank=True)
    state = FSMField(max_length=32, choices=State.choices, default=State.OPEN)
    create_verification = models.CharField(
        max_length=16,
        choices=CreateVerification.choices,
        default=CreateVerification.PENDING,
    )
    create_verified_at = models.DateTimeField(null=True, blank=True)

    objects = PullRequestManager()

    class Meta:
        db_table = "teatree_pull_request"
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["url"],
                name="unique_pull_request_url",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.repo} #{self.iid}"

    @transition(field="state", source=State.OPEN, target=State.REVIEW_REQUESTED)
    def request_review(self, *, slack_url: str = "", review_requested_at: "datetime | None" = None) -> None:
        if slack_url:
            self.slack_url = slack_url
        self.review_requested_at = review_requested_at or timezone.now()

    def record_review_request(self, *, slack_url: str = "", review_requested_at: "datetime | None" = None) -> None:
        """Record the posted review request on this row and commit it, then let its ticket follow into review_requested.

        Call it outside a transaction: the ticket's gates read git before its own write window opens.
        """
        tickets = cast("type[Ticket]", apps.get_model("core", "Ticket")).objects
        with transaction.atomic():
            self.request_review(slack_url=slack_url, review_requested_at=review_requested_at)
            self.save()
        with tickets.get(pk=self.ticket_id).read_git_before_requesting_review(), transaction.atomic():
            tickets.select_for_update().get(pk=self.ticket_id).request_review_when_ready()

    @transition(field="state", source=State.REVIEW_REQUESTED, target=State.APPROVED)
    def approve(self) -> None:
        pass

    @transition(field="state", source=State.APPROVED, target=State.REVIEW_REQUESTED)
    def lose_approval(self) -> None:
        pass

    @transition(field="state", source=[State.OPEN, State.REVIEW_REQUESTED, State.APPROVED], target=State.MERGED)
    def mark_merged(self) -> None:
        pass

    @transition(field="state", source=[State.OPEN, State.REVIEW_REQUESTED, State.APPROVED], target=State.CLOSED)
    def mark_closed(self) -> None:
        """Record that the forge closed this PR WITHOUT merging it.

        MERGED is deliberately not a source: a merge is irreversible and terminal,
        so a later "not open" reading of a merged PR must never demote it to CLOSED.
        :meth:`void_merge` is the one sanctioned MERGED -> CLOSED edge.
        """

    @transition(field="state", source=State.MERGED, target=State.CLOSED, conditions=[_merge_is_voided])
    def void_merge(self) -> None:
        """The forge still reports the PR merged, so only a recorded ``MergeVoid`` may close the row."""
