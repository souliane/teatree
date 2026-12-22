"""The loop names a reaction family runs in are the loop domains' own names, and are spelled once."""

import ast
from pathlib import Path

from teatree.loop.job_identity import Domain
from teatree.loop.scanners.event_reactions import loops
from teatree.loops.registry import iter_loops


def test_each_loop_name_is_the_domain_it_stands_for() -> None:
    assert {domain.value: domain for domain in Domain if domain.value in vars(loops).values()} == {
        loops.SHIP_LOOP: Domain.SHIP,
        loops.INBOX_LOOP: Domain.INBOX,
        loops.REVIEW_LOOP: Domain.REVIEW,
        loops.FOLLOWUP_LOOP: Domain.FOLLOWUP,
        loops.HOUSEKEEPING_LOOP: Domain.HOUSEKEEPING,
        loops.TICKETS_LOOP: Domain.TICKETS,
        loops.ISSUE_IMPLEMENTER_LOOP: Domain.ISSUE_IMPLEMENTER,
    }


def test_the_backlog_sweep_loop_name_is_a_registered_loop() -> None:
    assert loops.BACKLOG_SWEEP_LOOP in {loop.name for loop in iter_loops()}


def test_the_news_loop_name_is_a_registered_loop() -> None:
    assert loops.NEWS_LOOP in {loop.name for loop in iter_loops()}


def test_no_scanner_module_spells_a_reaction_loop_name_a_second_time() -> None:
    scanners = Path(loops.__file__).resolve().parents[1]
    names = {domain.value for domain in Domain if domain.value in vars(loops).values()}
    spelled = [
        f"{path.relative_to(scanners)}:{node.lineno}"
        for path in sorted(scanners.rglob("*.py"))
        if path != Path(loops.__file__).resolve()
        for node in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and node.value.value in names
        and any(isinstance(target, ast.Name) and target.id.endswith("_LOOP") for target in node.targets)
    ]

    assert spelled == []
