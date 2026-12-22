import inspect
import re
from collections.abc import Iterable
from pathlib import Path
from pkgutil import resolve_name

import pytest

import teatree
from teatree.instance_packages import INSTANCE_PACKAGES
from tests._factory_owned import instance_sources

PRODUCER = re.compile(r"\bschedule_implementing\(|\bexecution_reason=")

FACTORY = "fixed text, ids and URLs only"
OWNER = "the owner's own text, reaching the agent through the owner-only answer path"
OWNER_STORE = (
    "the owner's words the owner-ask store points at (their direct messages and sessions, the ledger import, "
    "and `asks add`); the brief carries the scrubbed agent summary and the pointer, never the words"
)
ASK_GATED = "quotes issue or gap titles, but the phase has no shell and each item waits for the owner"
READER = "copies a recorded reason and mints none"
MINT = "writes the reason its caller hands it and composes none"
BOUNDED_LABEL = "quotes a write label limited to letters and spaces, and the owner's reply only as fixed words"
SPLIT_NOTE = "fixed text, ids, paths and branch names, plus the one free note the agent that splits the ticket passes"
FENCED_OVERLAY = "quotes other people's text and fences it with untrusted_text.fence"
FENCED_BY_PATCH = "quotes other people's text; a core patch fences it"

PRODUCERS: dict[str, tuple[str, int]] = {
    "agents/runner_outcomes.py": (FENCED_BY_PATCH, 1),
    "src/teatree/merge_gates/merge_rework.py": (FENCED_OVERLAY, 1),
    "src/teatree/ops/models/owner_ask_dispatch.py": (OWNER_STORE, 2),
    "src/teatree/started_tickets/investigation.py": (MINT, 1),
    "src/teatree/started_tickets/ladder.py": (FENCED_OVERLAY, 2),
    "src/teatree/started_tickets/parks.py": (FENCED_OVERLAY, 1),
    "src/teatree/started_tickets/push_answers.py": (FACTORY, 1),
    "core/management/commands/tasks_session_view.py": (READER, 1),
    "core/models/auto_review_dispatch.py": (FACTORY, 1),
    "core/models/critic_dispatch.py": (FACTORY, 1),
    "core/models/directive_dispatch.py": (OWNER, 1),
    "core/models/task.py": (FACTORY, 1),
    "core/models/task_handoff.py": (OWNER, 6),
    "core/models/ticket_e2e_route.py": (MINT, 1),
    "core/models/task_enqueue.py": (MINT, 1),
    "core/models/task_phase_slot.py": (MINT, 1),
    "core/models/ticket_external_review.py": (FACTORY, 1),
    "core/models/ticket_scheduling.py": (FACTORY, 2),
    "core/task_parts/split.py": (SPLIT_NOTE, 1),
    "loop/own_mr_fix_rounds.py": (MINT, 1),
    "loop/default_branch_repair.py": (FENCED_OVERLAY, 1),
    "loop/persistence.py": (FACTORY, 2),
    "core/factory/parked_ticket_decision.py": (FACTORY, 1),
    "core/factory/phase_task_mint.py": (MINT, 2),
    "loop/scanners/active_tickets.py": (FACTORY, 1),
    "loop/scanners/architectural_review.py": (FACTORY, 1),
    "loop/scanners/backlog_sweep.py": (ASK_GATED, 1),
    "loop/scanners/docs_refresh.py": (FACTORY, 1),
    "loop/scanners/evals.py": (FACTORY, 1),
    "loop/scanners/phase_cadence.py": (FACTORY, 1),
    "loop/scanners/provision_smoke.py": (FACTORY, 1),
    "loop/scanners/scanning_news.py": (FACTORY, 1),
    "loop/scanners/triage_assessor.py": (ASK_GATED, 1),
    "loop/shipping_hold_settle.py": (FACTORY, 1),
    "loop/slack_answer/orchestration.py": (OWNER, 1),
    "loop/transient_requeue.py": (FENCED_BY_PATCH, 3),
    "loop/transient_requeue_halt.py": (FACTORY, 1),
    "loop/transient_requeue_disposal.py": (FACTORY, 4),
    "loops/directive_loop/implement.py": (OWNER, 1),
    "loops/dream/gap_attach.py": (ASK_GATED, 1),
}
FENCING_PATCH_TARGETS = {
    "loop/transient_requeue.py": "teatree.agents.envelope_contract.refused_envelope_instruction",
    "agents/runner_outcomes.py": "teatree.agents.runner_outcomes.record_round_handoff",
}


def _sites(texts: Iterable[tuple[str, str]]) -> dict[str, int]:
    counts = {key: len(PRODUCER.findall(text)) for key, text in texts}
    return {key: count for key, count in counts.items() if count}


def _added_lines(patch: str) -> str:
    return "\n".join(line for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++"))


FENCE_LOOKUP = re.compile(r"\boverlay\.untrusted_text\b")
FENCE_CALL = re.compile(r"\buntrusted\.fence(?:_verbatim)?\(")


def _fences(added: str) -> bool:
    return FENCE_LOOKUP.search(added) is not None and FENCE_CALL.search(added) is not None


def _producing_sites() -> dict[str, int]:
    core = Path(teatree.__file__).parent
    instance = set(instance_sources())
    return _sites(
        [
            (str(path.relative_to(core)), path.read_text("utf-8"))
            for path in core.rglob("*.py")
            if path.relative_to(core).parts[0] not in INSTANCE_PACKAGES and path not in instance
        ]
        + [(f"src/teatree/{path.relative_to(core)}", path.read_text("utf-8")) for path in sorted(instance)]
    )


def test_every_site_that_mints_a_task_reason_is_classified_and_counted_and_none_is_stale() -> None:
    assert _producing_sites() == {path: sites for path, (_, sites) in PRODUCERS.items()}


def test_a_second_site_in_a_classified_file_and_a_site_a_patch_adds_are_both_counted() -> None:
    patch = (
        "target\n--- a/f.py\n+++ b/f.py\n"
        "-    execution_reason=old\n     execution_reason=kept\n+    execution_reason=new\n"
    )

    assert _sites([("core/models/task.py", "execution_reason=a\nschedule_implementing(b)"), ("core/x.py", "-")]) == {
        "core/models/task.py": 2
    }
    assert _sites([("patches/p.patch", _added_lines(patch))]) == {"patches/p.patch": 1}


@pytest.mark.parametrize(("path", "target"), sorted(FENCING_PATCH_TARGETS.items()))
def test_a_core_producer_that_quotes_other_people_fences_it_where_it_mints_the_reason(path: str, target: str) -> None:
    assert PRODUCERS[path][0] == FENCED_BY_PATCH
    assert _fences(inspect.getsource(resolve_name(target)))


FENCE_HOMES = re.compile(
    r"^[ \t]*from teatree\.(?:brief_fencing\.untrusted_text import .*\bfence"
    r"|core\.intake\.untrusted_fence import .*\bverbatim_fencing)\b",
    re.MULTILINE,
)


@pytest.mark.parametrize("path", sorted(path for path, (kind, _) in PRODUCERS.items() if kind == FENCED_OVERLAY))
def test_a_producer_classified_as_fencing_calls_the_fence_home(path: str) -> None:
    source = (Path(teatree.__file__).parent / path.removeprefix("src/teatree/")).read_text("utf-8")

    assert FENCE_HOMES.search(source)
    assert re.search(r"\bfence\(|\bverbatim_fencing\(\)\.fence\(", source)
