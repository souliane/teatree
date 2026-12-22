"""SHA-bound, PUBLISHED green-E2E evidence artifact for the mandatory-E2E gate.

The mandatory-E2E gate is satisfied by green E2E evidence that is both bound to
the exact reviewed tree AND **published where reviewers read it** — a run
recorded only in the teatree DB does NOT satisfy the gate. ``E2eMandatoryRun`` is that durable
record: one row per ``(ticket, repository, head_sha, spec, lane, tenant, target)``, carrying the run ``result``
and the ``posted_url`` link of the forge note the evidence was posted in.

The gate reads it via :meth:`has_green_evidence`, true only when a green run whose
``posted_url`` is a forge note link exists for the ticket at the given SHA — a green run
at an earlier commit carries to a later one only when that commit is on the same line of history and changed
nothing outside ``test-plans/``, and a green run whose
evidence was never published does NOT satisfy the gate (the same SHA-binding
``MergeClear`` uses for its CLEAR, plus the published-proof requirement).

Re-recording the same execution identity updates the existing evidence row.
A red run stays at its recorded head. A passing fix records a green run at the new head.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import ClassVar, Self
from urllib.parse import urlsplit

from django.db import models, transaction
from django.utils import timezone

from teatree.core.modelkit.e2e_lane import SpecLeg
from teatree.core.models.e2e_lane_receipt import E2eLaneReceipt
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_checkouts import e2e_run_heads, open_merge_requests
from teatree.utils.git_remote import host_from_remote
from teatree.utils.pr_ref import project_key
from teatree.utils.url_slug import pr_ref_from_url, slug_from_issue_or_pr_url

GREEN_RESULT = "green"
#: A comment on an issue or a merge request, by the address its own forge serves it at.
NOTE_LINK = (
    r"^https?://(?:github\.com/[^#\s]+/(?:issues|pull)/[0-9]+#issuecomment-"
    r"|(?!github\.com/)[^#\s]+/(?:-/)?(?:merge_requests|issues|work_items)/[0-9]+#note_)[0-9]+$"
)


def is_note_link(url: str) -> bool:
    return re.search(NOTE_LINK, url) is not None


@dataclass(frozen=True, slots=True)
class E2eRunEvidence:
    """The execution identity, outcome and published note for one spec run."""

    result: str
    posted_url: str = ""
    target: str = "unknown"
    tenant: str = ""
    lane: str = ""
    receipt: E2eLaneReceipt | None = None


def _canonical_sha(head_sha: str) -> str:
    return head_sha.strip().lower()


def _names_spec(recorded: str, required: str) -> bool:
    """Whether a recorded spec path names *required*, written from the repo root or from a directory inside it."""
    return recorded == required or ("/" in recorded and required.endswith(f"/{recorded}"))


type _Run = tuple[str, str, str, str, str | None, str | None]
_RUN_COLUMNS = ("lane", "spec", "tenant", "target", "receipt__repo", "receipt__head_sha")


def _names_leg(leg: SpecLeg, spec: str) -> bool:
    return spec == leg.spec if leg.lane else _names_spec(spec, leg.spec)


def _serves(leg: SpecLeg, run: _Run) -> bool:
    lane, spec, tenant, target, repo, head = run
    return (
        lane == leg.lane
        and _names_leg(leg, spec)
        and (not leg.repo or repo == leg.repo)
        and (not leg.head_sha or head == leg.head_sha)
        and target in leg.targets
        and (not leg.tenant or tenant == leg.tenant)
    )


def _fails(leg: SpecLeg, run: _Run) -> bool:
    lane, spec, tenant, target, repo, _ = run
    on_environment = target in leg.targets or target == E2eMandatoryRun.Target.UNKNOWN
    return (
        lane in {"", leg.lane}
        and _names_leg(leg, spec)
        and (not leg.repo or repo is None or repo == leg.repo)
        and on_environment
        and (not leg.tenant or tenant in {"", leg.tenant})
    )


def _covered(leg: SpecLeg, green: list[_Run], red: list[_Run]) -> bool:
    return not any(_fails(leg, run) for run in red) and any(_serves(leg, run) for run in green)


def _repository_from_note(url: str) -> str:
    if not is_note_link(url):
        return ""
    if ref := pr_ref_from_url(url):
        return f"{ref.host}/{project_key(ref.slug)}"
    try:
        path = urlsplit(url).path
    except ValueError:
        return ""
    if slug := project_key(slug_from_issue_or_pr_url(path)):
        return f"{host_from_remote(url)}/{slug}"
    return ""


def _repository_host(ticket: Ticket, slug: str) -> str:
    hosts = {
        ref.host
        for url in open_merge_requests(ticket).values_list("url", flat=True)
        if (ref := pr_ref_from_url(url)) is not None and project_key(ref.slug) == slug and ref.host
    }
    if hosts:
        return next(iter(hosts)) if len(hosts) == 1 else ""
    issue = ticket.issue_url
    return host_from_remote(issue) if project_key(slug_from_issue_or_pr_url(urlsplit(issue).path)) == slug else ""


class E2eMandatoryRunQuerySet(models.QuerySet["E2eMandatoryRun"]):
    def at_checkout(self, ticket: Ticket, heads: Iterable[str], *, repo_slug: str = "", host: str = "") -> Self:
        runs = self.filter(ticket=ticket, head_sha__in=e2e_run_heads(ticket, [_canonical_sha(head) for head in heads]))
        if not (repo_slug or host):
            return runs
        slug = project_key(repo_slug)
        resolved_host = host or _repository_host(ticket, slug)
        if not (slug and resolved_host):
            return runs.none()
        repository = f"{resolved_host}/{slug}"
        legacy = runs.filter(repository="", lane="", posted_url__regex=NOTE_LINK).values_list("pk", "posted_url")
        legacy_ids = [pk for pk, url in legacy if _repository_from_note(url) == repository]
        unplaced_red = models.Q(repository="", posted_url="", result=self.model.Result.RED)
        return runs.filter(models.Q(repository=repository) | models.Q(pk__in=legacy_ids) | unplaced_red)

    def published(self) -> "E2eMandatoryRunQuerySet":
        """The runs whose evidence sits in a forge note: ``posted_url`` links one."""
        return self.filter(
            models.Q(lane="") | models.Q(receipt__posted_url=models.F("posted_url")),
            posted_url__regex=NOTE_LINK,
        )

    def covers(self, specs: Iterable[str] = ()) -> bool:
        """Whether a run exists and every one of *specs* is named by one of these runs."""
        recorded = set(self.values_list("spec", flat=True))
        return bool(recorded) and all(any(_names_spec(run, spec) for run in recorded) for spec in specs)

    def uncovered(self, legs: Iterable[SpecLeg], *, red: Self | None = None) -> tuple[SpecLeg, ...]:
        """The *legs* none of these runs serves, a leg a run of *red* fails at the same head staying unserved there.

        The one home of the e2e rule "a new or changed spec passed on its target before merge"
        (``/t3:e2e`` § "Four rules every spec meets", rule 4) wherever green evidence is counted. A
        run serves a leg when it names the leg's lane and spec, ran on one of the leg's environments and, for a
        leg that names a tenant, ran as that tenant. A run on a local stack, a ``stack`` run or one
        recorded without a target serves none: it has neither the environment's shared accounts and
        roles nor its data, which is where a spec first fails. A run of the change's own build
        against a deployed test environment records ``dev``. A red run fails a leg it serves,
        and one recorded with no tenant or no target fails every tenant or environment it could have run on.
        """
        green = list(self.values_list(*_RUN_COLUMNS))
        failed = [] if red is None else list(red.values_list(*_RUN_COLUMNS))
        return tuple(leg for leg in legs if not _covered(leg, green, failed))

    def first_failure(self, legs: tuple[SpecLeg, ...]) -> "E2eMandatoryRun | None":
        red = self.filter(result=E2eMandatoryRun.Result.RED)
        if not legs:
            return red.first()
        for row in red.values_list("pk", *_RUN_COLUMNS):
            pk, lane, spec, tenant, target, repo, head = row
            if any(_fails(leg, (lane, spec, tenant, target, repo, head)) for leg in legs):
                return red.get(pk=pk)
        return None

    def satisfies(self, legs: Iterable[SpecLeg], *, red: Self | None = None) -> bool:
        return self.exists() and not self.uncovered(legs, red=red)


class E2eMandatoryRun(models.Model):
    """One recorded E2E run for a ticket at a reviewed tree."""

    class Result(models.TextChoices):
        GREEN = "green", "Green"
        RED = "red", "Red"

    class Target(models.TextChoices):
        UNKNOWN = "unknown", "Unknown"
        DEV = "dev", "Dev"
        QA = "qa", "QA"
        LOCAL = "local", "Local"
        STACK = "stack", "Stack"

    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        related_name="e2e_mandatory_runs",
    )
    head_sha = models.CharField(max_length=64)
    spec = models.CharField(max_length=512)
    result = models.CharField(max_length=16, choices=Result.choices)
    target = models.CharField(max_length=16, choices=Target.choices, default=Target.UNKNOWN)
    lane = models.CharField(max_length=255, blank=True, default="")
    repository = models.CharField(max_length=511, blank=True, default="")
    tenant = models.CharField(max_length=64, blank=True, default="")
    # The link of the forge note the evidence was posted in; anything else, empty included, is
    # recorded-but-unpublished and does NOT satisfy the gate.
    posted_url = models.CharField(max_length=512, blank=True, default="")
    receipt = models.ForeignKey(E2eLaneReceipt, null=True, blank=True, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(default=timezone.now)

    objects = E2eMandatoryRunQuerySet.as_manager()

    class Meta:
        db_table = "teatree_e2e_mandatory_run"
        ordering: ClassVar = ["-recorded_at"]
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["ticket", "repository", "head_sha", "spec", "lane", "tenant", "target"],
                name="uniq_e2e_mandatory_run_leg",
            )
        ]

    def __str__(self) -> str:
        return (
            f"e2e-run<ticket={self.ticket_id}@{self.head_sha[:8]} tenant={self.tenant} target={self.target} "  # ty: ignore[unresolved-attribute]
            f"lane={self.lane or '-'} {self.spec}={self.result}>"
        )

    @property
    def evidence_published(self) -> bool:
        return type(self).objects.filter(pk=self.pk).published().exists()

    @classmethod
    def record(
        cls,
        *,
        ticket: Ticket,
        head_sha: str,
        spec: str,
        result: str,
        posted_url: str = "",
    ) -> "E2eMandatoryRun":
        """Record evidence from a caller that cannot name the execution target."""
        return cls.record_evidence(
            ticket=ticket,
            head_sha=head_sha,
            spec=spec,
            evidence=E2eRunEvidence(result=result, posted_url=posted_url),
        )

    @classmethod
    def record_evidence(
        cls,
        *,
        ticket: Ticket,
        head_sha: str,
        spec: str,
        evidence: E2eRunEvidence,
    ) -> "E2eMandatoryRun":
        """Record (or update) the E2E run for its execution identity.

        Idempotent on the natural key: a rerun of the same spec in the same lane, tenant and
        environment at the same tree updates the existing row's ``posted_url`` and timestamp rather than
        appending a duplicate. A red run stays: a later green run of that tenant and environment at
        the same tree is refused, and a green run elsewhere never satisfies a leg the red run fails,
        because the fix for a red run is a new commit and the green run belongs to that new tree.
        A red run recorded with no tenant fails every tenant, and one with an unknown target every environment.
        A green run whose ``posted_url`` is not a forge note link is recorded but does NOT satisfy the gate.
        """
        clean_sha = _canonical_sha(head_sha)
        clean_spec = spec.strip()
        normalized = evidence.result.strip().lower()
        if normalized not in cls.Result.values:
            msg = f"Unknown E2E result {evidence.result!r}; expected one of {', '.join(cls.Result.values)}."
            raise ValueError(msg)
        normalized_target = evidence.target.strip().lower() or cls.Target.UNKNOWN
        if normalized_target not in cls.Target.values:
            msg = f"Unknown E2E target {evidence.target!r}; expected one of {', '.join(cls.Target.values)}."
            raise ValueError(msg)
        leg = {
            "ticket": ticket,
            "repository": evidence.receipt.repository_key if evidence.receipt else "",
            "head_sha": clean_sha,
            "spec": clean_spec,
            "lane": evidence.lane.strip(),
            "tenant": evidence.tenant.strip().lower(),
            "target": normalized_target,
        }
        with transaction.atomic():
            # Serialize even the first red and green writes, when no run row exists to lock.
            Ticket.objects.select_for_update().get(pk=ticket.pk)
            earlier = cls.objects.filter(ticket=ticket, head_sha=clean_sha, spec=clean_spec)
            if repository := leg["repository"]:
                earlier = earlier.filter(repository__in=("", repository))
            failing = earlier.filter(
                models.Q(lane="") | models.Q(lane=leg["lane"]),
                models.Q(tenant="") | models.Q(tenant=leg["tenant"]),
                models.Q(target=cls.Target.UNKNOWN) | models.Q(target=normalized_target),
                result=cls.Result.RED,
            )
            if normalized == cls.Result.GREEN and failing.exists():
                msg = (
                    f"A red run of {clean_spec} is recorded at {clean_sha[:12]} and stays. "
                    "Commit the fix and record the green run at the new head."
                )
                raise ValueError(msg)
            row, _created = cls.objects.update_or_create(
                **leg,
                defaults={
                    "result": normalized,
                    "posted_url": evidence.posted_url.strip(),
                    "receipt": evidence.receipt,
                    "recorded_at": timezone.now(),
                },
            )
            return row

    @classmethod
    def green_and_red_runs(
        cls, ticket: Ticket, head_sha: str, *, repo_slug: str = "", host: str = ""
    ) -> tuple[E2eMandatoryRunQuerySet, E2eMandatoryRunQuerySet]:
        """The green AND PUBLISHED runs, and the red ones, at *head_sha* or an earlier plan-only head.

        A green run whose ``posted_url`` is not a forge note link does NOT count — the evidence must
        be published where reviewers read it, not merely recorded locally.
        """
        runs = cls.objects.at_checkout(ticket, (head_sha,), repo_slug=repo_slug, host=host)
        return runs.filter(result=GREEN_RESULT).published(), runs.filter(result=cls.Result.RED)

    @classmethod
    def uncovered_legs(
        cls, ticket: Ticket, head_sha: str, legs: Iterable[SpecLeg], *, repo_slug: str = "", host: str = ""
    ) -> tuple[SpecLeg, ...]:
        green, red = cls.green_and_red_runs(ticket, head_sha, repo_slug=repo_slug, host=host)
        return green.uncovered(legs, red=red)

    @classmethod
    def has_green_evidence(
        cls, ticket: Ticket, head_sha: str, *, legs: Iterable[SpecLeg] = (), repo_slug: str = "", host: str = ""
    ) -> bool:
        """True iff green AND PUBLISHED E2E runs at *head_sha* or an earlier plan-only head serve each of *legs*."""
        green, red = cls.green_and_red_runs(ticket, head_sha, repo_slug=repo_slug, host=host)
        return green.satisfies(legs, red=red)

    @classmethod
    def has_visual_verification(cls, ticket: Ticket) -> bool:
        """True iff *ticket* has any green AND PUBLISHED E2E run — the visual attestation.

        The snapshot-baseline gate runs at commit time, when the tree the new
        baseline lands on has no SHA yet, so it cannot bind to a specific
        ``head_sha`` the way :meth:`has_green_evidence` does. It instead reads
        this per-ticket signal: a green run whose evidence was PUBLISHED proves
        the rendered result was verified and shown, which is exactly the
        visual-verification attestation a baseline change needs. A green run
        whose ``posted_url`` is not a forge note link (recorded-but-unpublished) does not
        count — the verification must have been published, matching the mandatory-E2E
        gate's published-proof rule.
        """
        return cls.objects.filter(ticket=ticket, result=GREEN_RESULT).published().exists()
