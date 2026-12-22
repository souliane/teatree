"""The one filer of a smoke fix ticket: one open issue per box and check that did not work, whichever run found it."""

import re

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.intake.forge_payload import body_of
from teatree.ops.models.smoke_run_score import how_started
from teatree.seam_default.repos import declared_repos
from teatree.smoke import smoke_rubric
from teatree.smoke.smoke_blockers import fix_line
from teatree.smoke.smoke_ticket import file_issue, run_prefix
from teatree.ticket_intake.factory_instance import FactoryInstance, valid_box_name

FIX_MARKER = "factory-smoke-fix:"


def _same_fix(description: str, instance: str, check_id: str) -> bool:
    """An open fix issue of an earlier run of this box covers the same check: a row that stays red keeps one issue."""
    line = rf"^{re.escape(FIX_MARKER)} {re.escape(run_prefix(instance))}\S*/{re.escape(check_id)}$"
    return re.search(line, description, re.MULTILINE) is not None


def file_fix_ticket(host: CodeHostBackend, header: smoke_rubric.Header, entry: smoke_rubric.Entry) -> str:
    """File the fix issue of *entry* unless one of this box is open for its check; its link, or ``""``."""
    marker = f"{FIX_MARKER} {header.run}/{entry.id}"
    if any(
        _same_fix(body_of(found), header.instance, entry.id)
        for found in host.search_open_issues(repo=declared_repos().factory_project, query=entry.id)
    ):
        return ""
    labels = [FactoryInstance.label_of(header.instance)] if valid_box_name(header.instance) else []
    body = (
        f"{marker}\n\nThe smoke run {header.run} on {header.instance} (image {header.image}, started "
        f"{how_started(header.run)}) found that "
        f"{entry.capability} {entry.result}: {entry.tested}\n\nEvidence: {entry.evidence}\n\n"
        f"How to fix: {entry.fix or fix_line(entry.evidence)}"
    )
    return file_issue(host, f"Smoke test: {entry.capability} {entry.result} ({entry.id})", body, labels)
