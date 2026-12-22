"""One evidence post's request, completed from the run files it names: a lane receipt or the facts a run recorded."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import UUID

from teatree.core.management.commands._test_plan.evidence_note import RUN_FILE_SUFFIX, read_run_file
from teatree.core.models.e2e_lane_receipt import E2eLaneReceipt
from teatree.core.send_proxy import OutboundBlockedError


@dataclass(frozen=True, slots=True)
class EvidencePost:
    mr_iid: int
    repo: str = ""
    title: str = "Test Plan"
    body: str = ""
    files: list[str] = field(default_factory=list)
    specs: list[str] = field(default_factory=list)
    result: str = ""
    target: str = ""
    tenant: str = ""
    plan_file: str = ""
    receipt: E2eLaneReceipt | None = None

    @property
    def note_key(self) -> str:
        return self.receipt.note_key if self.receipt is not None else ""

    def refuse_files_not_here(self) -> None:
        """Files are read where t3 runs, so a path that is not there refuses the post before anything is sent."""
        missing = [name for name in self.files if not Path(name).is_file()]
        if missing:
            msg = (
                f"--files {', '.join(missing)}: no such file where t3 runs, so nothing was posted. "
                "For pictures kept elsewhere, upload them to the merge request on the forge, embed their links in "
                "the note (or in --body), then record the run with --posted-url set to the merge request note's link: "
                "it counts the pictures the note embeds that resolve on its project."
            )
            raise OutboundBlockedError(msg)


def _lane_receipt(facts: Mapping[str, object]) -> E2eLaneReceipt:
    try:
        receipt_id = UUID(str(facts.get("receipt_id", "")))
    except ValueError as exc:
        msg = "A named lane needs its runner's complete receipt."
        raise OutboundBlockedError(msg) from exc
    receipt = E2eLaneReceipt.objects.filter(pk=receipt_id).first()
    if receipt is None or any(facts.get(key) != value for key, value in receipt.payload().items()):
        msg = "The run file differs from the runner's stored receipt."
        raise OutboundBlockedError(msg)
    return receipt


def with_run_files(request: EvidencePost) -> EvidencePost:
    run_files = [name for name in request.files if name.endswith(RUN_FILE_SUFFIX)]
    if not run_files:
        return replace(request, receipt=None)
    files = [read_run_file(name) for name in run_files]
    named = [facts for facts in files if facts.get("lane") or "receipt_id" in facts]
    rest = [name for name in request.files if name not in run_files]
    plan_file = next(
        (str(facts["plan_file"]) for facts in reversed(files) if facts.get("plan_file")), request.plan_file
    )
    request = replace(request, files=rest, plan_file=plan_file)
    if named:
        if len(named) != 1:
            msg = "Post one named lane receipt at a time."
            raise OutboundBlockedError(msg)
        receipt = _lane_receipt(named[0])
        return replace(
            request,
            specs=[receipt.spec],
            result=receipt.result,
            target=receipt.target,
            tenant=receipt.tenant,
            receipt=receipt,
        )
    facts = {key: value for file in files for key, value in file.items()}
    specs = facts.get("specs")
    return replace(
        request,
        specs=[str(spec) for spec in specs] if isinstance(specs, list) else [],
        result=str(facts.get("result", request.result)),
        target=str(facts.get("target", request.target)),
        tenant=str(facts.get("tenant", request.tenant)),
        receipt=None,
    )
