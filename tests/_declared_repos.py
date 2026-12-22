"""The one seam for the repositories a test declares: the ``repos`` row the home reads, pinned for the test.

Each helper merges into the row already pinned, keyed on the canonical project path, so kits stack in any order.
"""

import copy
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from teatree.config import repos_row
from teatree.config.repos_row import INSTANCE_KEYS, REVIEWED_BY_THE_FACTORY, RowRead
from teatree.core.review.review_route import ReviewChannel, ReviewedByFactory
from teatree.seam_default.repos import RepoSpec, TrackerSpec
from teatree.utils.gitlab_project_path import canonical_project_path

type Entry = dict[str, object]

STANDARD_ACTIONS = (
    "read",
    "review",
    "comment",
    "push_branch",
    "open_mr",
    "merge",
    "approve",
    "write_issue",
    "merge_unattended",
    "change_ci",
    "write_repository",
)
BOT_ACTIONS = (*STANDARD_ACTIONS, "write_as_bot", "sweep_issues")
RULED_ACTIONS = tuple(action for action in STANDARD_ACTIONS if action not in {"change_ci", "write_repository"})
FACTORY_ACTIONS = (*BOT_ACTIONS, "review_unasked")
FORMER_GROUP_ACTIONS = {
    "bot-authored": FACTORY_ACTIONS,
    "colleague": RULED_ACTIONS,
    "other engineering": STANDARD_ACTIONS,
    "operations": tuple(action for action in STANDARD_ACTIONS if action != "merge_unattended"),
}


def current_row() -> dict[str, object]:
    pinned = repos_row._STATE.pinned
    value = pinned.value if pinned is not None else None
    return copy.deepcopy(value) if isinstance(value, dict) else {}


def pin_row(monkeypatch: pytest.MonkeyPatch, value: Mapping[str, object] | None, *, readable: bool = True) -> None:
    """Serve *value* as the stored row for the rest of the test; ``readable=False`` stands for a store that failed."""
    monkeypatch.setattr(repos_row._STATE, "pinned", RowRead(value, readable=readable))
    monkeypatch.setattr(repos_row._STATE, "cached", None)


def entry(name: str, project_path: str, **declared: object) -> Entry:
    """A repository entry with the fields every row needs, the given ones in their place."""
    return {
        "name": name,
        "project_path": project_path,
        "default_branch": "main",
        "owner": "engineering",
        "review": REVIEWED_BY_THE_FACTORY,
        "enforces_mr_metadata": False,
        "actions": [
            action for action in STANDARD_ACTIONS if action != "merge_unattended" or declared.get("owner") != "devops"
        ],
        **declared,
    }


def reviewed(name: str, project_path: str, **declared: object) -> Entry:
    """A repository row that grants reading and reviewing, nothing more."""
    return entry(name, project_path, actions=["read", "review"], **declared)


def spec_entry(spec: RepoSpec, **declared: object) -> Entry:
    review = REVIEWED_BY_THE_FACTORY if isinstance(spec.review, ReviewedByFactory) else spec.review.name
    return entry(
        spec.name,
        spec.project_path,
        default_branch=spec.default_branch,
        owner=spec.owner.value,
        review=review,
        enforces_mr_metadata=spec.enforces_mr_metadata,
        ci_test_jobs=list(spec.ci_test_jobs),
        **declared,
    )


def tracker_entry(tracker: TrackerSpec) -> Entry:
    return {
        "name": tracker.name,
        "project_path": tracker.project_path,
        "routes": dict(tracker.routes),
    }


def channels_of(specs: Iterable[RepoSpec], *extra: ReviewChannel) -> dict[str, str]:
    used = [spec.review for spec in specs if isinstance(spec.review, ReviewChannel)]
    return {channel.name: channel.channel_id for channel in (*used, *extra)}


def _keeping_ci_protection(fields: Entry) -> Entry:
    """A repository whose CI files are protected keeps that when a later entry restates its actions."""
    if not fields.get("protected_ci_files"):
        return fields
    return {**fields, "actions": [action for action in fields.get("actions", ()) if action != "change_ci"]}  # type: ignore[union-attr]


def _identity(fields: Entry) -> tuple[str, str]:
    return str(fields.get("forge", "gitlab")), canonical_project_path(str(fields["project_path"]))


def _merge_into(row: dict[str, object], repositories: Iterable[Entry], top: Mapping[str, object]) -> dict[str, object]:
    held: dict[str, Entry] = dict(row.get("repositories", {}))  # type: ignore[call-overload]
    by_path = {_identity(fields): name for name, fields in held.items()}
    for item in repositories:
        fields = {key: value for key, value in item.items() if key != "name"}
        known = by_path.get(_identity(item))
        if known is not None:
            held[known] = _keeping_ci_protection({**held[known], **fields})
        else:
            held[str(item["name"])] = fields
            by_path[_identity(item)] = str(item["name"])
    row["repositories"] = held
    for key, supplied in top.items():
        value = supplied
        if key in INSTANCE_KEYS:
            row["instance"] = {**row.get("instance", {}), key: value}  # type: ignore[dict-item]
            continue
        if key == "trackers" and isinstance(value, list):
            value = {str(item["name"]): {k: v for k, v in item.items() if k != "name"} for item in value}
        previous = row.get(key)
        row[key] = {**previous, **value} if isinstance(previous, dict) and isinstance(value, dict) else value
    return row


def row_of(*repositories: Entry, **top: object) -> dict[str, object]:
    """A whole ``repos`` row from repository entries and top-level keys, in the shape the setting stores."""
    return _merge_into({}, repositories, top)


def merged(repositories: Iterable[Entry] = (), **top: object) -> dict[str, object]:
    """The pinned row with *repositories* and the top-level keys *top* merged in, keyed on the project path."""
    return _merge_into(current_row(), repositories, top)


def declare(monkeypatch: pytest.MonkeyPatch, repositories: Iterable[Entry] = (), **top: object) -> dict[str, object]:
    """Merge *repositories* and *top* into the pinned row and pin the result for the rest of the test."""
    row = merged(repositories, **top)
    pin_row(monkeypatch, row)
    return row


@contextmanager
def declaring(repositories: Iterable[Entry] = (), *, readable: bool = True, **top: object) -> Iterator[None]:
    """The same merge as :func:`declare`, pinned only inside the ``with`` block."""
    with (
        patch.object(repos_row._STATE, "pinned", RowRead(merged(repositories, **top), readable=readable)),
        patch.object(repos_row._STATE, "cached", None),
    ):
        yield


_DETAILS = {"closed": "closed_exempt_issues"}


def mark(
    monkeypatch: pytest.MonkeyPatch, flag: str, projects: Collection[str] | Mapping[str, Mapping[str, object]]
) -> None:
    """Set *flag* on exactly *projects* (declaring any not yet in the row) and clear it on every other repository.

    A mapping gives each project's details as well, such as its ``protected_ci_files``.
    """
    details = projects if isinstance(projects, Mapping) else {project: {} for project in projects}
    wanted = {canonical_project_path(project): (project, dict(extra)) for project, extra in details.items()}
    row = current_row()
    repositories: dict[str, Entry] = {}
    for name, fields in row.get("repositories", {}).items():  # type: ignore[union-attr]
        key = canonical_project_path(str(fields["project_path"]))
        kept = {field: value for field, value in fields.items() if field != _DETAILS.get(flag)}
        repositories[name] = {**kept, flag: True, **wanted.pop(key)[1]} if key in wanted else {**kept, flag: False}
    for project, extra in wanted.values():
        added = entry(project.rpartition("/")[2], project)
        name = str(added.pop("name"))
        repositories[name] = {**added, flag: True, **extra}
    pin_row(monkeypatch, {**row, "repositories": repositories})


def mark_actions(
    monkeypatch: pytest.MonkeyPatch,
    projects: Collection[str] | Mapping[str, Mapping[str, object]],
    *,
    add: Collection[str] = (),
    remove: Collection[str] = (),
) -> None:
    details = projects if isinstance(projects, Mapping) else {project: {} for project in projects}
    repositories: list[Entry] = []
    for project, extra in details.items():
        current = current_row().get("repositories", {})
        known = (
            next((fields for fields in current.values() if fields["project_path"] == project), {})
            if isinstance(current, dict)
            else {}
        )
        actions = sorted((set(known.get("actions", STANDARD_ACTIONS)) | set(add)) - set(remove))
        repositories.append({**entry(project.rpartition("/")[2], project), **known, **extra, "actions": actions})
    declare(monkeypatch, repositories)
