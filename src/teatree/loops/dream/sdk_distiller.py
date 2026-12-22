"""The real LLM distiller: extract root-cause clusters in one tool-free harness turn.

This is the only place the dream pass touches an LLM. :func:`sdk_distill` is the default
:class:`~teatree.loops.dream.engine.Distiller` the engine injects; tests pass a fake so the
engine — and every phase around it — runs with no LLM. The concern split out of
:mod:`teatree.loops.dream.engine` is the LLM call + defensive JSON parse.

The configured harness runs one tool-free turn on the cheap tier. Its watchdog bounds the
whole turn, and a failed turn propagates so the pass remains due.

:func:`_extract_json_array` finds the model's top-level JSON array tolerating bracket-heavy
prose around it (a balanced-bracket scan, not the prior greedy first-``[`` … last-``]``
span that swallowed prose brackets and silently yielded 0). :func:`sdk_distill`
classifies an empty return into a :class:`~teatree.loops.dream.engine.DistillEmptyReason`
so a genuine no-consolidation is told from a broken parse; :func:`sdk_distiller` is the
clusters-only convenience for callers that do not need that diagnostic.

:func:`deterministic_cluster_key` is the idempotency anchor — sha256 over the normalized
member set, NOT the LLM's prose slug, matching the ``ConsolidatedMemory`` docstring.
Two runs that group the same members under different wording upsert to one ledger row.
"""

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, cast

from teatree.agents.one_shot import OneShotSpec, run_one_shot_strict
from teatree.core.intake.untrusted_fence import Fencing, verbatim_fencing
from teatree.loops.dream._shared import SLACK_KINDS
from teatree.loops.dream.engine import DistilledCluster, DistillEmptyReason, DistillResult
from teatree.loops.dream.json_scan import first_object_bearing_array
from teatree.loops.dream.replay import ConsolidationExtract, WeightedSnippet

if TYPE_CHECKING:
    from teatree.agents._runner_env import ChildEnvResolver

_DISTILL_SYSTEM_PROMPT = (
    "You consolidate an agent's recent feedback and lessons into durable rules. "
    "Group the snippets by ROOT CAUSE. Emit ONE imperative rule per group, and a "
    "group ONLY when it cites a SPECIFIC real mistake quoted from the snippets — "
    "never invent a rule with no cited mistake."
)

_DISTILL_PROMPT_TEMPLATE = (
    "Consolidate the following weighted snippets into root-cause clusters.\n\n"
    "Return ONLY a JSON array. Each element is an object with keys: "
    "rule (one imperative sentence), "
    "source_files (the snippet paths the rule cites — copy them verbatim), "
    "is_binding (true when a source is a BINDING/user-correction), "
    "verified_citation (a VERBATIM substring copied from one of the cited "
    "snippets — the specific real mistake the rule would have prevented; do NOT "
    "paraphrase, the quote must appear word-for-word in the snippet), "
    "durable_destination (a suggested home). Do NOT emit a cluster_key — the "
    "system derives it deterministically from source_files.\n\n"
    "Emit an element ONLY when verified_citation is a real quote present in a "
    "cited snippet below. If nothing meets the bar, return [].\n\n"
    "Look too for each point where a person had to step in although the factory could have settled it: "
    "a card that need not have been raised, an answered card raised again, an answer not applied, a reply "
    "asking what a card meant, a message chasing a missing result. Name in the rule the step that would "
    "remove it. Say every rule in your own words and never copy a person's sentence into it. A line tagged "
    "assistant on a card is the factory's own word and never teaches a rule; only a person's line can correct it.\n\n"
    "Snippets:\n{snippets}"
)

#: The wall clock ONE distiller turn may take — the connect, the query AND the drain.
#: Public because it is the per-call cost
#: :meth:`teatree.loops.dream.pass_config.PassBudget.allows_new_call` must reserve before
#: launching another batch: a call started with less than this left can overrun the pass
#: budget by its whole value.
DISTILL_WATCHDOG_SECONDS = 5 * 60
#: ``cluster_key`` is NO LONGER required from the LLM — it is derived deterministically
#: from the member set, matching the ``ConsolidatedMemory`` docstring's "sha256
#: over the normalized member identities". A reworded slug for the same root cause used
#: to fork a duplicate row; the deterministic key upserts instead.
_REQUIRED_CLUSTER_KEYS = ("rule", "source_files", "is_binding", "verified_citation")

#: A fenced ```json … ``` block the model may wrap its array in. Tried after a direct
#: decode and before the balanced-bracket scan in :func:`_extract_json_array`.
_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def deterministic_cluster_key(source_files: Sequence[str]) -> str:
    """The idempotency anchor: sha256 over the normalized, sorted member identities.

    The cluster's identity is its MEMBER SET, not the LLM's prose: two distiller runs
    that group the same members under different slugs derive the SAME key and upsert to
    one row (member order does not matter — the paths are normalized + sorted first).
    A blank/whitespace-only path is dropped before hashing. This matches the model
    docstring that already claims a sha256 ``cluster_key``.
    """
    members = sorted({path.strip() for path in source_files if path.strip()})
    return hashlib.sha256("\n".join(members).encode("utf-8")).hexdigest()


def sdk_distill(extract: ConsolidationExtract, *, child_env: "ChildEnvResolver | None" = None) -> DistillResult:
    """The real distiller: one bounded headless SDK call, parsed defensively.

    An empty extract short-circuits without an LLM call. Otherwise one bounded
    turn through :func:`_run_distiller_turn` produces JSON, which is parsed into
    clusters; malformed or partial JSON yields no clusters rather than a crash.
    When 0 clusters result, the :class:`~teatree.loops.dream.engine.DistillResult`
    carries WHY (empty raw / unparsable / all-entries-dropped / genuine empty
    array) so the operator can tell a healthy no-consolidation from a broken parse.
    An SDK failure propagates so the command marks the pass attempted-not-
    succeeded (staleness keeps firing) — never laundered into a fake success.

    *child_env* injects the credential resolver; ``None`` uses the production
    :func:`~teatree.agents._runner_env.system_child_env`.
    """
    if not extract.snippets:
        return DistillResult(clusters=[], empty_reason=DistillEmptyReason.NOTHING_TO_CONSOLIDATE)
    raw = _run_distiller_turn(extract, child_env=child_env)
    return _parse_distill_result(raw)


def sdk_distiller(
    extract: ConsolidationExtract, *, child_env: "ChildEnvResolver | None" = None
) -> list[DistilledCluster]:
    """Clusters-only distiller for callers that do not need the empty-reason diagnostic."""
    return sdk_distill(extract, child_env=child_env).clusters


def _render_snippets(extract: ConsolidationExtract, fencing: Fencing | None = None) -> str:
    fencing = fencing or verbatim_fencing()
    return "\n\n".join(
        f"--- {snippet.path} (weight={snippet.weight}) ---\n{_fenced_text(snippet, fencing)}"
        for snippet in extract.snippets
    )


def _fenced_text(snippet: WeightedSnippet, fencing: Fencing) -> str:
    return fencing.fence(snippet.kind, snippet.text) if snippet.kind in SLACK_KINDS else snippet.text


def _run_distiller_turn(extract: ConsolidationExtract, *, child_env: "ChildEnvResolver | None" = None) -> str:
    """Distil the fenced snippets with the harness selected for tool-free turns."""
    fencing = verbatim_fencing()
    prompt = _DISTILL_PROMPT_TEMPLATE.format(snippets=_render_snippets(extract, fencing))
    spec = OneShotSpec(
        system_prompt=_DISTILL_SYSTEM_PROMPT,
        standing_line=fencing.standing_line,
        persist_session=False,
        timeout_seconds=DISTILL_WATCHDOG_SECONDS,
    )
    return run_one_shot_strict(prompt, spec, child_env=child_env) or ""


def _parse_distill_result(raw: str) -> DistillResult:
    """Parse the distiller's reply into clusters AND classify an empty result.

    Drops malformed entries so one bad element never discards a valid batch. When the
    result is empty the reason distinguishes a broken parse (empty/whitespace raw,
    unparsable raw, or an array whose every entry was malformed) from a genuine empty
    array (the model found nothing to consolidate — healthy).
    """
    if not raw.strip():
        return DistillResult(clusters=[], empty_reason=DistillEmptyReason.EMPTY_RAW)
    payload = _extract_json_array(raw)
    if payload is None:
        return DistillResult(clusters=[], empty_reason=DistillEmptyReason.UNPARSABLE, raw_excerpt=raw)
    clusters: list[DistilledCluster] = []
    for entry in payload:
        cluster = _coerce_cluster(entry)
        if cluster is not None:
            clusters.append(cluster)
    if clusters:
        return DistillResult(clusters=clusters, empty_reason=None)
    if payload:
        return DistillResult(clusters=[], empty_reason=DistillEmptyReason.ALL_ENTRIES_DROPPED, raw_excerpt=raw)
    return DistillResult(clusters=[], empty_reason=DistillEmptyReason.NOTHING_TO_CONSOLIDATE)


def _extract_json_array(raw: str) -> list[object] | None:
    """Find the model's top-level JSON array, tolerating bracketed prose around it.

    Three tiers, first hit wins: (1) the stripped reply IS a JSON array; (2) a fenced
    ```json code block holds one; (3) a balanced-bracket scan
    (:func:`~teatree.loops.dream.json_scan.first_object_bearing_array`) returns the
    first top-level ``[`` span carrying an object, else the first decodable list. The
    scan — not the prior greedy first-``[`` … last-``]`` span — makes bracket-heavy
    prose (markdown links, ``#N`` refs, regex classes) around the array safe: a prose
    ``[…]`` that is not valid JSON is skipped, and a prose scalar/empty array
    appearing BEFORE the real cluster array no longer wins over it. A genuine
    empty array as the whole reply still resolves via tier 1, so the healthy 0-cluster
    path is untouched.
    """
    direct = _loads_array(raw.strip())
    if direct is not None:
        return direct
    for match in _JSON_FENCE.finditer(raw):
        fenced = _loads_array(match.group(1).strip())
        if fenced is not None:
            return fenced
    return first_object_bearing_array(raw)


def _loads_array(text: str) -> list[object] | None:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, list) else None


def _coerce_cluster(entry: object) -> DistilledCluster | None:
    """One model-emitted element as a cluster, or ``None`` when its shape is not the contract.

    ``is_binding`` must be a JSON boolean, not merely truthy: ``bool("false")`` is True,
    so a stringified reply flipped every cluster to BINDING — and a BINDING row is one
    :class:`~teatree.core.models.ConsolidatedMemory` refuses to expire or retire forever.
    """
    if not isinstance(entry, Mapping):
        return None
    fields = cast("Mapping[str, object]", entry)
    if any(key not in fields for key in _REQUIRED_CLUSTER_KEYS):
        return None
    source_files = fields["source_files"]
    is_binding = fields["is_binding"]
    if not isinstance(source_files, list) or not isinstance(is_binding, bool):
        return None
    paths = [str(path) for path in source_files]
    return DistilledCluster(
        cluster_key=deterministic_cluster_key(paths),
        rule=str(fields["rule"]),
        source_files=paths,
        is_binding=is_binding,
        verified_citation=str(fields["verified_citation"]),
        durable_destination=str(fields.get("durable_destination", "")),
    )


__all__ = ["deterministic_cluster_key", "sdk_distill", "sdk_distiller"]
