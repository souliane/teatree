"""Distillation engine for the idle-time dream pass.

This module is the single, well-named entry point the dream cron exercises so
the whole orchestration around it — the in-flight lease, the ``--dry-run``
no-write path, ``DreamRunMarker`` stamping, and the staleness alarm — is fully
testable WITHOUT an LLM.

The pass runs in three phases, adapted from arXiv:2606.03979 (schedule + safety
ordering only — no weight updates):

Phase 1 (replay / extract) — :func:`enumerate_members` lists the curated memory
files (``*/memory/*.md`` under ``~/.claude/projects``, re-read regardless of age)
and the part of every session transcript no pass has read yet (``*/*.jsonl`` main
sessions, ``*/<session>/subagents/agent-*.jsonl`` sub-agents, ``*/*/tasks/*.output``
task outputs; the cursor of each moves only once its read is distilled);
:func:`build_extract` reads them, ranks by weight (user-correction
BINDING/``feedback_*`` highest, then retro findings, cold reviews, deny-streaks,
other), keeps only high-signal transcript lines, and bounds the total size hard
so the LLM prompt can never blow up.

Phase 2 (cluster / distill) — the injected :class:`Distiller` groups the extract
by root cause and returns one imperative :class:`DistilledCluster` per group,
each citing a real mistake present in the extract. :func:`distill_in_batches`
splits the weighted member set into tractable batches (capped by
``T3_DREAM_MAX_DISTILL_MEMBERS``) so a single oversized call can never silently
return nothing, then merges the per-batch clusters by ``cluster_key``; a batch
that returns 0 clusters from a NON-empty member set is counted and logged rather
than swallowed. The real distiller (:func:`~teatree.loops.dream.sdk_distiller.
sdk_distiller`, a sibling module — the LLM-call + JSON-parse concern, split out of
this engine) makes ONE bounded headless ``claude-agent-sdk`` call per batch
(the headless-runner invocation shape) and parses its JSON defensively; tests inject
a fake so the engine needs no LLM. The cluster identity is the deterministic sha256
``cluster_key`` over the member set (not the LLM's prose), so a reworded slug upserts
to one ledger row instead of forking a duplicate.

Phase 3 (write to the ledger) — :func:`write_clusters` rejects any uncited /
unknown-source / blank-citation cluster (no hallucinated memories), idempotently
upserts by ``cluster_key`` via the manager (no duplicate rows on re-run), and
never destructively overwrites a BINDING row's rule.

The output store is the DB-backed :class:`~teatree.core.models.ConsolidatedMemory`
ledger; :func:`write_clusters` reuses its ``record_cluster`` factory rather than
bypassing the manager.

Phase 3b (propose evals) — when ``run_consolidation`` is
given an ``EvalProposalRequest``, the sibling :mod:`teatree.loops.dream.eval_proposer`
maps each grounded cluster to an inert eval CANDIDATE and appends it to a JSONL
review queue. This realises the "a behavioural drift is not fixed until an
anti-vacuous eval pins it" rule from the dreaming side, but only as a CANDIDATE:
a core-maker / human ratifies each into a real ``under_load`` scenario (pollution
preamble + discriminating matchers + ``_pass``/``_fail`` fixtures + the teeth
proof). The engine never autonomously writes a scenario file or a fixture — the
LLM-generated, self-anti-vacuous derivation is the deferred follow-up the design
issue specifies.

The file-side phases over the discovered ``~/.claude`` memory dirs are LIVE
(§ 6) and run from the cron command after the pass,
fault-isolated: phase 4 cross-link
(:mod:`teatree.loops.dream.cross_link`), phase 5 ``MEMORY.md`` re-index
(:mod:`teatree.loops.dream.reindex`), and phase 6 decay / archive
(:mod:`teatree.loops.dream.decay`). They are invoked by
``teatree.core.management.commands.dream``, not by this engine, which owns only
the transcript-side replay → cluster → distill → ledger pipeline (phases 1-3).

The § 4 acceptance gates (a)-(f) are LIVE (:mod:`teatree.loops.dream.gates`):
the cron snapshots each memory dir BEFORE and AFTER the file-side phases, runs the
six gates (retention / interference / consolidation-happened / index-budget /
monotonicity / no-loss-audit) and POPULATES the ``DreamQaProbe`` corpus (formerly
a dead model) by replaying a probe derived from each memory's signature line. A
failing gate marks the pass attempted-not-succeeded (staleness keeps firing), so a
lossy / delete-only / no-op consolidation is caught rather than stamped success.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from pathlib import PurePosixPath
from re import Match
from typing import TYPE_CHECKING, Protocol

from django.db import transaction

from teatree.core.modelkit.source_reference import source_references
from teatree.loops.dream._shared import SLACK_CARD_KIND
from teatree.loops.dream.card_signals import record_card_findings
from teatree.loops.dream.citation_snap import negated_edge, snap_citation, verbatim_spans
from teatree.loops.dream.destination import EVIDENCE_PATH
from teatree.loops.dream.must_fix import record_must_fix
from teatree.loops.dream.own_words import in_own_words, person_lines
from teatree.loops.dream.replay import ConsolidationExtract, build_extract, enumerate_members
from teatree.loops.dream.transcript_reads import commit_read_marks

if TYPE_CHECKING:
    from teatree.loops.dream.eval_proposer import EvalProposalRequest
    from teatree.loops.dream.pass_config import PassBudget

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DistilledCluster:
    """One root-cause cluster the distiller returns — a candidate ledger row."""

    cluster_key: str
    rule: str
    source_files: list[str]
    is_binding: bool
    verified_citation: str
    durable_destination: str


class DistillEmptyReason(StrEnum):
    """WHY a distiller produced 0 clusters — so a healthy-0 is told from a broken-0.

    ``NOTHING_TO_CONSOLIDATE`` is the only HEALTHY value (the model returned a real
    empty array — nothing met the consolidation bar). The other three are broken
    output the operator must act on: ``EMPTY_RAW`` (the model returned empty /
    whitespace), ``UNPARSABLE`` (no decodable JSON array in the reply), and
    ``ALL_ENTRIES_DROPPED`` (an array decoded but every element was malformed).
    """

    NOTHING_TO_CONSOLIDATE = "nothing_to_consolidate"
    EMPTY_RAW = "empty_raw"
    UNPARSABLE = "unparsable"
    ALL_ENTRIES_DROPPED = "all_entries_dropped"

    @property
    def is_broken(self) -> bool:
        """True when the distiller could not do its job, as opposed to having nothing to do.

        The distinction decides whether the whole pass failed: a broken reply means the
        consolidation never happened (an unauthenticated ``claude`` answers
        ``Not logged in · Please run /login``, which is non-blank prose carrying no JSON
        array), whereas a genuine empty array means it happened and found nothing.
        """
        return self is not DistillEmptyReason.NOTHING_TO_CONSOLIDATE


@dataclass(frozen=True, slots=True)
class DistillResult:
    """A distiller call's clusters plus, when empty, WHY.

    ``empty_reason`` is set exactly when ``clusters`` is empty and ``None`` otherwise,
    so :func:`distill_in_batches` can surface a broken parse distinctly from a genuine
    no-consolidation in its 0-cluster WARNING. ``raw_excerpt`` carries a bounded slice
    of the reply behind a BROKEN reason, so the operator reads the actual refusal
    instead of a bare ``unparsable`` they can only explain by instrumenting the code.
    """

    clusters: list[DistilledCluster]
    empty_reason: DistillEmptyReason | None
    raw_excerpt: str = ""


class Distiller(Protocol):
    """The injected LLM seam: extract → root-cause clusters.

    The production distiller returns a :class:`DistillResult` carrying the clusters and,
    when empty, the :class:`DistillEmptyReason` so the 0-cluster path is diagnosable. A
    test fake may return a bare ``list[DistilledCluster]``; :func:`distill_in_batches`
    normalizes both, so a minimal fake never constructs a diagnostic it has no basis for.
    """

    def __call__(self, extract: ConsolidationExtract) -> list[DistilledCluster] | DistillResult: ...


@dataclass(frozen=True, slots=True)
class WriteOutcome:
    """The ledger-write tally for one pass: rows written vs ungrounded rows rejected.

    ``rejected`` counts clusters the reject guard dropped (empty / unknown-source /
    invented-quote citations) — the hallucinated-rule shapes the ledger must never
    persist. Each rejection is logged at WARNING by :func:`write_clusters`, so a
    silently-ungrounded distiller batch is surfaced, never swallowed.
    """

    written: int
    rejected: int
    rejected_keys: frozenset[str] = field(default_factory=frozenset, compare=False)


@dataclass(frozen=True, slots=True)
class DistillPolicy:
    """How ONE pass runs its distil phase: WHICH distiller, and under WHAT wall clock.

    The two travel together because they answer the same question — how the metered
    half of a pass is bounded. ``distiller=None`` selects the real SDK distiller;
    ``budget=None`` leaves the walk unbounded (the manual and test path).
    """

    distiller: "Distiller | None" = None
    budget: "PassBudget | None" = None


_DEFAULT_DISTILL = DistillPolicy()


@dataclass(frozen=True, slots=True)
class DreamRunResult:
    clusters_recorded: int
    members_replayed: int
    dry_run: bool
    evals_proposed: int = 0
    empty_batches: int = 0
    #: How many snippets the bounded extract actually fed the distiller — the honest
    #: "distilled N snippet(s)" metric (0 clusters from many snippets is a real signal,
    #: not a healthy quiet night).
    snippets_distilled: int = 0
    #: How many candidate clusters the ledger-write reject guard dropped as ungrounded.
    clusters_rejected: int = 0
    #: Batches whose distiller call RAISED, and batches whose reply was BROKEN
    #: (unauthenticated / unparsable / every entry malformed). Either means the
    #: consolidation did not happen, which is why :attr:`distillation_broken` fails
    #: the pass rather than reporting a quiet night.
    failed_batches: int = 0
    broken_batches: int = 0
    #: One line per failed / broken batch, carrying the reason AND the reply excerpt,
    #: so the operator reads ``Not logged in · Please run /login`` on the FAIL line
    #: instead of a bare ``unparsable``.
    distill_diagnostics: tuple[str, ...] = ()
    #: Members a per-pass batch cap could not reach. They are carried to the next pass
    #: via the distill cursor, never dropped; a non-zero count is WARNED so a pass that
    #: saw only part of the corpus says so.
    deferred_members: int = 0
    #: Selected batches the pass's wall-clock budget turned away, told apart from the
    #: ones the count cap never selected. Reported so a pass that stopped on the CLOCK
    #: never reads like one that finished the corpus.
    budget_stopped_batches: int = 0
    #: The ranked extract this pass built, so the command can reuse it for the
    #: compliance-measurement phase instead of re-enumerating +
    #: re-reading every member a second time. ``None`` only on a pass that built none.
    extract: "ConsolidationExtract | None" = None

    @property
    def distillation_broken(self) -> bool:
        """True when the distiller could not do its job on at least one batch."""
        return bool(self.failed_batches or self.broken_batches)


def write_clusters(
    clusters: Sequence[DistilledCluster],
    extract: ConsolidationExtract,
    *,
    dry_run: bool,
    overlay: str = "",
) -> WriteOutcome:
    """Idempotently record valid clusters into the ConsolidatedMemory ledger.

    A cluster is rejected (counted, LOGGED at WARNING, never written) when its
    ``source_files`` is empty, cites a path not present in *extract*, or its
    ``verified_citation`` is blank, or does not appear (whitespace-normalized, on WHOLE
    words and with no negator at either edge) in a cited snippet's text AND cannot be
    snapped to a window whose token delta is limited to articles
    (:func:`~teatree.loops.dream.citation_snap.snap_citation`) — one that adds,
    drops or changes a meaning-bearing word is rejected as a composed quote, and one cut
    out of `doesn't` or lifted from just after `must never` as an inverted one. These are the
    hallucinated-rule shapes the ledger must never persist, including a
    real-path-but-invented-quote citation. :func:`check_grounding` names WHICH failed, and
    the WARNING carries that reason, so an ungrounded distiller batch is surfaced. A valid
    cluster is upserted by ``cluster_key`` through the manager factory, so a
    re-run that re-clusters the same members updates the row in place instead of
    duplicating it. A BINDING row's ``rule`` is never destructively overwritten.

    Before the reject guard, any MEMORY_ONLY cluster whose rule already shows a
    recurrence is reclassified off its memory destination: the root-KPI
    rule forbids re-promoting another memory for a recurrence, so it is sent to a
    teatree-core destination and Pass-2 triage tickets it as a core gap instead.

    Returns a :class:`WriteOutcome` tallying rows written vs rejected. Under *dry_run*
    the tally is computed but nothing is written.
    """
    from teatree.loops.dream.compliance import reclassify_recurring_memory_clusters
    from teatree.loops.dream.compliance_attribution import rule_memory_slugs

    clusters = reclassify_recurring_memory_clusters(clusters, rule_slugs=rule_memory_slugs(extract))
    snippet_texts = {str(snippet.path): normalize_ws(snippet.text) for snippet in extract.snippets}
    snippet_weights = {str(snippet.path): snippet.weight for snippet in extract.snippets}
    written = 0
    rejected_keys: list[str] = []
    for cluster in clusters:
        verdict = check_grounding(cluster, snippet_texts)
        reason = verdict.reason or _factory_words_only_reason(verdict.cluster, extract)
        if reason is not None:
            rejected_keys.append(cluster.cluster_key)
            logger.warning(
                "dream ledger REJECTED an ungrounded cluster (rule=%r, source_files=%s): %s — not recording it.",
                cluster.rule[:120],
                cluster.source_files,
                reason,
            )
            continue
        written += 1
        if not dry_run:
            grounded = verdict.cluster
            _upsert(
                finding_of(grounded, extract),
                max_member_weight=_cited_max_weight(grounded, snippet_weights),
                overlay=overlay,
            )
    return WriteOutcome(written=written, rejected=len(rejected_keys), rejected_keys=frozenset(rejected_keys))


def finding_of(cluster: DistilledCluster, extract: ConsolidationExtract) -> DistilledCluster:
    """*cluster* as the ledger and every later surface hold it: its rule in the factory's own words, its citation an id.

    The grounding quote stays in memory only. A destination, or a file path in the rule, that a cited person wrote
    is dropped, so no message picks one.
    """
    cited = {str(path) for path in cluster.source_files}
    said = [
        (str(snippet.path), line)
        for snippet in extract.snippets
        for line in person_lines(snippet.text, kind=snippet.kind)
    ]
    reference = source_references(str(path) for path in cluster.source_files)
    cited_words = [normalize_ws(line).lower() for path, line in said if path in cited]

    def written_by_a_cited_person(text: str) -> bool:
        needle = normalize_ws(text).lower()
        return bool(needle) and any(needle in words for words in cited_words)

    def pointer_for_a_path_a_person_wrote(path: Match[str]) -> str:
        return f"(see {reference})" if written_by_a_cited_person(path.group()) else path.group()

    own_words_rule = in_own_words(cluster.rule, [line for _, line in said], reference)
    return replace(
        cluster,
        rule=EVIDENCE_PATH.sub(pointer_for_a_path_a_person_wrote, own_words_rule),
        verified_citation=reference,
        durable_destination=""
        if written_by_a_cited_person(cluster.durable_destination)
        else cluster.durable_destination,
    )


def _factory_words_only_reason(cluster: DistilledCluster, extract: ConsolidationExtract) -> str | None:
    """Why a quote from a card's own lines is no lesson: only a person's reply can correct the factory."""
    cited = {str(path) for path in cluster.source_files}
    snippets = [snippet for snippet in extract.snippets if str(snippet.path) in cited]
    if not any(snippet.kind == SLACK_CARD_KIND for snippet in snippets):
        return None
    citation = normalize_ws(cluster.verified_citation)
    persons_words = [
        " ".join(person_lines(snippet.text, kind=snippet.kind)) if snippet.kind == SLACK_CARD_KIND else snippet.text
        for snippet in snippets
    ]
    if any(citation in normalize_ws(words) for words in persons_words):
        return None
    return "its verified_citation quotes the factory's own words on a card, and only a person's reply can correct it"


#: Unicode punctuation folded to its ASCII equivalent before the grounding
#: substring test. A decoded transcript may carry a smart quote / em-dash where the
#: model's citation used the straight form (or the reverse), so both operands are
#: folded SYMMETRICALLY (:func:`normalize_ws` runs on the snippet index AND on the
#: citation). The fold canonicalises both sides of that substring test AND of the
#: :func:`~teatree.loops.dream.citation_snap.snap_citation` fallback, where a citation the
#: word-bounded test misses is admitted only when its token delta against the located window
#: is empty or limited to articles and neither edge drops a negator — so an invented, composed
#: or inverted citation is still rejected.
_PUNCT_FOLD = str.maketrans(
    {
        "\u2018": "'",  # left single quotation mark
        "\u2019": "'",  # right single quotation mark
        "\u201a": "'",  # single low-9 quotation mark
        "\u201b": "'",  # single high-reversed-9 quotation mark
        "\u201c": '"',  # left double quotation mark
        "\u201d": '"',  # right double quotation mark
        "\u201e": '"',  # double low-9 quotation mark
        "\u201f": '"',  # double high-reversed-9 quotation mark
        "\u2013": "-",  # en dash
        "\u2014": "-",  # em dash
        "\u2015": "-",  # horizontal bar
        "\u2212": "-",  # minus sign
        "\u2026": "...",  # horizontal ellipsis
    }
)


def normalize_ws(text: str) -> str:
    return " ".join(text.translate(_PUNCT_FOLD).split())


@dataclass(frozen=True, slots=True)
class GroundingVerdict:
    """One cluster judged against an extract's snippets.

    ``cluster`` carries the cited sources canonicalised up to the extract's own
    snippet keys, so the ledger row, the weight lookup and the citation test all
    read the same form. ``reason`` is ``None`` exactly when the cluster is grounded.
    """

    cluster: DistilledCluster
    reason: str | None


def check_grounding(cluster: DistilledCluster, snippet_texts: Mapping[str, str]) -> GroundingVerdict:
    """Canonicalise *cluster*'s cited paths, then say WHY it is not grounded.

    The causes are reported apart because only the citation ones are a citation problem;
    one shared message sent every investigation to the citation. The last two are
    apart from each other too: a quote that located a real window and then changed a word
    is a composed quote, and saying "not present" of it hides the word that was changed.
    """
    present = check_cited_sources(cluster, snippet_texts)
    if present.reason is not None:
        return present
    return _check_citation(present.cluster, [snippet_texts[source] for source in present.cluster.source_files])


def check_cited_sources(cluster: DistilledCluster, snippet_texts: Mapping[str, str]) -> GroundingVerdict:
    """The source half of :func:`check_grounding`: every cited path is canonicalised and present in the extract."""
    sources = [_resolve_cited_path(str(path), snippet_texts) for path in cluster.source_files if str(path).strip()]
    resolved = replace(cluster, source_files=sources)
    if not sources:
        return GroundingVerdict(resolved, "it cites no source file")
    uncited = [source for source in sources if source not in snippet_texts]
    if uncited:
        return GroundingVerdict(resolved, f"its cited path {uncited[0]!r} is not among the extract's snippets")
    return GroundingVerdict(resolved, None)


def _check_citation(resolved: DistilledCluster, snippets: Sequence[str]) -> GroundingVerdict:
    """The citation half of :func:`check_grounding`: found, snapped, composed, cut, or absent."""
    citation = normalize_ws(resolved.verified_citation)
    if not citation:
        return GroundingVerdict(resolved, "its verified_citation is empty")
    cut_at = ""
    for snippet in snippets:
        for span in verbatim_spans(citation, snippet):
            cut = negated_edge(snippet, *span)
            if not cut:
                return GroundingVerdict(resolved, None)
            cut_at = cut_at or cut
    snap = snap_citation(citation, snippets)
    if snap.window is not None:
        return GroundingVerdict(replace(resolved, verified_citation=snap.window), None)
    if snap.composed:
        return GroundingVerdict(
            resolved,
            f"its verified_citation nearly quotes a cited snippet but differs from it by "
            f"{', '.join(snap.composed)} — a near-miss that changes a word is a composed quote, "
            f"not a paraphrase",
        )
    if cut_at or snap.cut_at:
        return GroundingVerdict(
            resolved,
            f"its verified_citation quotes a cited snippet but is cut at {cut_at or snap.cut_at!r} — "
            f"a quote starting or stopping at a negator asserts the opposite of the sentence it "
            f"was cut from",
        )
    return GroundingVerdict(resolved, f"its verified_citation {citation[:160]!r} is not present in a cited snippet")


def _resolve_cited_path(source: str, snippet_texts: Mapping[str, str]) -> str:
    """Canonicalise one cited source up to the snippet key naming the same file.

    The index is keyed by the absolute path :func:`build_extract` enumerated, while
    the distiller cites both that form and a bare filename in one batch. Matching is
    by whole trailing path components and only when EXACTLY one snippet matches, so a
    path the extract never carried stays unresolved and is still rejected.
    """
    if source in snippet_texts:
        return source
    cited = PurePosixPath(source).parts
    matches = [key for key in snippet_texts if PurePosixPath(key).parts[-len(cited) :] == cited]
    return matches[0] if len(matches) == 1 else source


def _cited_max_weight(cluster: DistilledCluster, snippet_weights: dict[str, int]) -> int:
    weights = [snippet_weights[str(path)] for path in cluster.source_files if str(path) in snippet_weights]
    return max(weights, default=0)


def _upsert(cluster: DistilledCluster, *, max_member_weight: int, overlay: str) -> None:
    from teatree.core.models import ConsolidatedMemory

    sources = [str(path) for path in cluster.source_files]
    row = ConsolidatedMemory.record_cluster(
        cluster_key=cluster.cluster_key,
        rule=cluster.rule,
        source_files=sources,
        member_count=len(sources),
        max_member_weight=max_member_weight,
        is_binding=cluster.is_binding,
        overlay=overlay,
        durable_destination=cluster.durable_destination,
        verified_citation=cluster.verified_citation,
    )
    # durable_destination is triage metadata, not the binding rule, so it stays current
    # on an existing row even when binding.
    if cluster.durable_destination and cluster.durable_destination != row.durable_destination:
        row.durable_destination = cluster.durable_destination
        row.save(update_fields=["durable_destination", "updated_at"])
    if row.status == ConsolidatedMemory.Status.CANDIDATE:
        row.mark_verified(cluster.verified_citation)
    if not row.is_binding:
        row.rule = cluster.rule
        row.source_files = sources
        row.member_count = len(sources)
        row.max_member_weight = max_member_weight
        row.verified_citation = cluster.verified_citation.strip()
        row.save(
            update_fields=[
                "rule",
                "source_files",
                "member_count",
                "max_member_weight",
                "durable_destination",
                "verified_citation",
                "updated_at",
            ]
        )
    ConsolidatedMemory.objects.supersede_covered_by(row)


def run_consolidation(
    *,
    overlay: str,
    since: datetime | None,
    dry_run: bool,
    eval_proposals: "EvalProposalRequest | None" = None,
    distill: DistillPolicy = _DEFAULT_DISTILL,
) -> DreamRunResult:
    """Run one consolidation pass: replay → extract → distill → write to ledger.

    *distill* carries the distil phase's two bounds. Its ``distiller`` defaults to the
    real SDK distiller; tests inject a fake so the engine runs without an LLM. A
    distiller failure propagates to the caller (the command marks the pass
    attempted-not-succeeded), never swallowed.

    *eval_proposals* is OFF by default (``None``): an unflagged pass is
    byte-identical to before. When a request is supplied, the sibling
    :mod:`teatree.loops.dream.eval_proposer` derives inert eval candidates from the
    grounded clusters and appends them to the review queue — only candidate
    descriptors, never a scenario file or fixture.

    Its ``budget`` is the pass's wall clock, forwarded to
    :func:`~teatree.loops.dream.distill.distill_in_batches`. It bounds only how many
    NEW distiller calls are launched; everything after the distiller runs regardless,
    which is the point: the pass ends by a decision, not by SIGKILL. ``None`` keeps the unbounded walk.
    """
    from teatree.loops.dream.distill import commit_distill_cursor, distill_in_batches
    from teatree.loops.dream.sdk_distiller import sdk_distill

    members = enumerate_members(since=since)
    extract = build_extract(members)
    outcome = distill_in_batches(
        extract, distiller=distill.distiller or sdk_distill, dry_run=dry_run, budget=distill.budget
    )
    clusters = outcome.clusters
    # Ledger writes and checkpoints describe the same durable work.
    with transaction.atomic():
        write_outcome = write_clusters(clusters, extract, dry_run=dry_run, overlay=overlay)
        if not dry_run:
            record_must_fix(extract, overlay=overlay)
            record_card_findings(extract, overlay=overlay)
        if write_outcome.rejected and outcome.next_cursor is not None:
            outcome = replace(outcome, next_cursor=None, rotation_advance=0)
        if outcome.next_cursor is not None:
            commit_distill_cursor(outcome.next_cursor)
        if not dry_run:
            consumed = (*outcome.accepted_marks(write_outcome.rejected_keys), *extract.unsignalled)
            commit_read_marks(consolidated=consumed, carried=extract.carried_marks)
    if outcome.deferred_members:
        sweep = outcome.sweep_passes
        logger.warning(
            "dream pass DEFERRED %d of %d snippet(s) — the per-pass batch cap bound; "
            "they are carried to the next pass by the distill cursor, not dropped. "
            "The cursor advanced %d of %d rotating batch(es), so a full corpus sweep takes %s.",
            outcome.deferred_members,
            len(extract.snippets),
            outcome.rotation_advance,
            outcome.rotation_len,
            f"~{sweep} pass(es)" if sweep else "UNBOUNDED passes — the cursor did not advance",
        )
    proposed = 0
    if eval_proposals is not None:
        from teatree.loops.dream import eval_proposer

        proposals = eval_proposer.propose_evals(clusters, extract, proposer=eval_proposals.proposer)
        proposed = eval_proposer.write_eval_proposals(proposals, dry_run=dry_run, out_path=eval_proposals.out_path)
    return DreamRunResult(
        clusters_recorded=write_outcome.written,
        members_replayed=len(members),
        dry_run=dry_run,
        evals_proposed=proposed,
        empty_batches=outcome.empty_batches,
        snippets_distilled=outcome.snippets_distilled,
        clusters_rejected=write_outcome.rejected,
        failed_batches=outcome.failed_batches,
        broken_batches=outcome.broken_batches,
        distill_diagnostics=outcome.diagnostics,
        deferred_members=outcome.deferred_members,
        budget_stopped_batches=outcome.budget_stopped_batches,
        extract=extract,
    )


__all__ = [
    "DistillEmptyReason",
    "DistillPolicy",
    "DistillResult",
    "DistilledCluster",
    "Distiller",
    "DreamRunResult",
    "GroundingVerdict",
    "WriteOutcome",
    "check_cited_sources",
    "check_grounding",
    "finding_of",
    "normalize_ws",
    "run_consolidation",
    "write_clusters",
]
