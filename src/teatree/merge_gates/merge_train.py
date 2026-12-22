"""Where a merge request stands on its project's merge train, read once per scan."""

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum
from functools import partial

from teatree.backends.gitlab.merge_trains import live_merge_text, merges_through_train
from teatree.core.merge.car_leave import leave_own_car as leave_car
from teatree.core.merge.car_leave import tell_of_a_car_left_riding
from teatree.core.merge.train_scan import (
    UnknownOwnCar,
    joined_by_the_factory,
    own_car_unknown,
    text_changed_since_the_factory_joined,
)
from teatree.core.review.gitlab_head_pipeline import is_merge_train_pipeline
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.loop.scanners.base import ScanSignal
from teatree.merge_gates.followup_signal import followup_signal
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef

#: GitLab merge-train car statuses while the car is still on the train; ``merged`` and ``skip_merged`` have left it.
_RIDING_STATUSES = frozenset({"idle", "stale", "fresh", "merging"})


class TrainStanding(StrEnum):
    DIRECT = "direct"
    OFF_TRAIN = "off_train"
    JOINING = "joining"
    RIDING = "riding"
    TEXT_CHANGED = "text_changed"
    DROPPED = "dropped"
    OWN_CAR_UNKNOWN = "own_car_unknown"


@dataclass(frozen=True, slots=True)
class TrainRead:
    standing: TrainStanding
    detail: str = ""
    #: The text changed since the factory's join at this head, under a car the factory does not know as its own.
    changed_under_another_car: bool = False


@dataclass(frozen=True, slots=True)
class _TrainScan:
    merge_request: GitLabMergeRequest
    detail: RawAPIDict
    head: str

    def riding(self, car: RawAPIDict | None) -> TrainRead:
        at = self.head[:8]
        changed = self.text_changed()
        if changed and joined_by_the_factory(_ref(self.merge_request), car):
            return TrainRead(
                TrainStanding.TEXT_CHANGED,
                f"its title and description at {at} are not the text the merge-message scan passed when the "
                f"factory put it on the merge train, so the factory takes its own car off and scans again",
            )
        return TrainRead(
            TrainStanding.RIDING, f"on the merge train ({_status(car)}) at {at}", changed_under_another_car=changed
        )

    def off_the_train(self) -> TrainRead:
        at = self.head[:8]
        if _armed(None, self.detail):
            return TrainRead(TrainStanding.JOINING, f"joins the merge train once the pipeline at {at} passes")
        if failed := self._failed_train_pipeline():
            return TrainRead(
                TrainStanding.DROPPED,
                f"the merge train pipeline {failed} failed at {at}: merge the target branch into this branch, "
                f"fix what that pipeline reports, and push",
            )
        return TrainRead(TrainStanding.OFF_TRAIN)

    def text_changed(self) -> bool:
        ref = _ref(self.merge_request)
        return text_changed_since_the_factory_joined(ref, self.head, partial(live_merge_text, self.detail))

    def _failed_train_pipeline(self) -> str:
        pushed = self.merge_request.head_pushed_at(self.head)
        trains = [
            pipeline
            for pipeline in self.merge_request.pipelines()
            if is_merge_train_pipeline(pipeline) and _created_after(pipeline, pushed)
        ]
        newest = max(trains, key=lambda pipeline: str(pipeline.get("created_at") or ""), default=None)
        if newest is None or newest.get("status") != "failed":
            return ""
        return str(newest.get("web_url") or newest.get("id") or "")


def read_train(merge_request: GitLabMergeRequest, detail: RawAPIDict, head: str) -> TrainRead:
    if not merges_through_train(merge_request.project_settings()):
        return TrainRead(TrainStanding.DIRECT)
    car = merge_request.train_car()
    scan = _TrainScan(merge_request, detail, head)
    if _armed(car, detail) and own_car_unknown(_ref(merge_request), head):
        changed = _rides(car) and scan.text_changed()
        return TrainRead(
            TrainStanding.OWN_CAR_UNKNOWN,
            UnknownOwnCar.line(head, scheduled=not _rides(car)),
            changed_under_another_car=changed,
        )
    return scan.riding(car) if _rides(car) else scan.off_the_train()


def scanned_train(merge_request: GitLabMergeRequest, detail: RawAPIDict, head: str) -> TrainRead:
    """:func:`read_train` for the scan: the owner is told once of a text that changed under a car that stays."""
    train = read_train(merge_request, detail, head)
    if train.changed_under_another_car:
        tell_of_a_car_left_riding(merge_request.url, head)
    if train.standing is TrainStanding.OWN_CAR_UNKNOWN:
        UnknownOwnCar.report(_ref(merge_request), url=merge_request.url, line=train.detail)
    return train


def auto_merge_armed(merge_request: GitLabMergeRequest, detail: RawAPIDict) -> bool:
    if _armed(None, detail):
        return True
    return merges_through_train(merge_request.project_settings()) and _armed(merge_request.train_car(), detail)


def leave_own_car(merge_request: GitLabMergeRequest) -> bool:
    return leave_car(_ref(merge_request), merge_request.train_car(), merge_request.leave_train)


def left_for_changed_text(merge_request: GitLabMergeRequest, url: str, why: str) -> ScanSignal:
    if leave_own_car(merge_request):
        return followup_signal("train_left", url, why)
    return followup_signal("on_train", url, "the car on the merge train is not the one the factory joined")


def _armed(car: RawAPIDict | None, detail: RawAPIDict) -> bool:
    """Whether GitLab will merge the request on its own: auto-merge is set, or its car rides the merge train."""
    return detail.get("merge_when_pipeline_succeeds") is True or _rides(car)


def _rides(car: RawAPIDict | None) -> bool:
    return _status(car) in _RIDING_STATUSES


def _status(car: RawAPIDict | None) -> str:
    return str(car.get("status") or "") if car else ""


def _ref(merge_request: GitLabMergeRequest) -> PrRef:
    return PrRef(merge_request.slug, merge_request.iid, "gitlab")


def _created_after(pipeline: RawAPIDict, pushed: dt.datetime) -> bool:
    created = str(pipeline.get("created_at") or "")
    return bool(created) and dt.datetime.fromisoformat(created) >= pushed
