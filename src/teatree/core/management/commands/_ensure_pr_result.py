"""What one ensure-pr run answers: its result shapes and the reasons it skips or defers."""

from typing import TypedDict


class EnsurePrResult(TypedDict, total=False):
    skipped: str
    branch: str
    url: str
    hint: str
    error: str
    waiting_for: str
    pushed_sha: str
    #: The skip left a PR owed. Read by the drain instead of matching skip prose,
    #: so a deferral stays distinguishable from the skips that discharge the obligation.
    owed: bool


class DischargeResult(TypedDict, total=False):
    """Outcome of the operator dropping an obligation the drain can never satisfy."""

    discharged: bool
    branch: str
    repo_path: str
    error: str


#: Not a deferral: nothing is owed, so it discharges rather than renewing the obligation.
EMPTY_DELTA_SKIP = "branch carries no changes over the default branch — its pull request would be empty"
#: Also not a deferral: a scratch clone is deleted when its review ends, so an obligation
#: against it could only ever retry until someone discharged it by hand.
DISPOSABLE_CHECKOUT_SKIP = "checkout is disposable (under a temp root) — its pull request could never be opened"
UNPUSHED_DEFERRAL = "branch not on remote yet — re-run after push completes"
PRE_PUSH_RACE_DEFERRAL = "remote ref not yet current (pre-push race) — re-run after push completes"
PR_UNKNOWN_DEFERRAL = "the branch's open-PR state could not be read — re-run once the forge answers"
REMOTE_UNKNOWN_DEFERRAL = "origin could not be read to tell whether the branch is on it — re-run once it answers"
AUTHOR_UNRESOLVABLE_DEFERRAL = "declared author does not resolve here — retry where it does"
REASON_MAX = 255
