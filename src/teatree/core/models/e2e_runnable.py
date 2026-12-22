import logging
import shlex
from dataclasses import replace
from typing import TYPE_CHECKING

from teatree.core.modelkit.e2e_lane import SpecLeg
from teatree.core.modelkit.e2e_spec_modes import SpecModes, SpecModesError
from teatree.core.models.e2e_blocked_outside import block_key
from teatree.core.models.e2e_task_target import REPAIR_PREFIX, E2eTaskTarget
from teatree.utils import git
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket

logger = logging.getLogger(__name__)
_SPEC_MAX_BYTES = 1024 * 1024
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})


def _read_spec(path: str, head: str, spec: str) -> str | None:
    try:
        entry = git.run_strict(repo=path, args=["--literal-pathspecs", "ls-tree", "-l", head, "--", spec])
        match entry.partition("\t")[0].split():
            case [mode, "blob", blob, size] if mode in _REGULAR_FILE_MODES and size.isdigit():
                if int(size) <= _SPEC_MAX_BYTES:
                    return git.run_strict_verbatim(repo=path, args=["cat-file", "blob", blob])
    except (CommandFailedError, UnicodeError):
        return None
    return None


def _unrunnable_legs(path: str, target: E2eTaskTarget, legs: tuple[SpecLeg, ...], modes: SpecModes) -> list[SpecLeg]:
    sources = {spec: _read_spec(path, target.head, spec) for spec in dict.fromkeys(leg.spec for leg in legs)}
    unrunnable = []
    for leg in legs:
        source = sources[leg.spec]
        if source is not None and (excluded := modes.excluded_targets(source, targets=leg.targets)):
            unrunnable.append(replace(leg, targets=excluded))
    return unrunnable


def runnable_repair_reason(ticket: "Ticket", path: str, target: E2eTaskTarget, required: tuple[SpecLeg, ...]) -> str:
    if not required:
        return ""
    try:
        modes = SpecModes.declared()
    except SpecModesError as exc:
        logger.warning("Cannot read the E2E suite's mode declaration: %s", exc)
        return ""
    if modes is None or not (unrunnable := _unrunnable_legs(path, target, required, modes)):
        return ""
    labels = "; ".join(leg.label for leg in unrunnable)
    spec_arg = shlex.quote(", ".join(dict.fromkeys(leg.spec for leg in unrunnable)))
    return (
        f"{REPAIR_PREFIX} for {labels}. Use the suite's shared-mode setup and cleanup. "
        "Commit and push to this request so the run can use the new published head. "
        f"If the shared stack cannot serve them, use `t3 <overlay> ticket e2e-blocked {ticket.pk} "
        f"--head-sha {block_key(target.head, target.request_id)} --cause stack --spec {spec_arg} "
        '--detail "<what is missing>"`.'
    )
