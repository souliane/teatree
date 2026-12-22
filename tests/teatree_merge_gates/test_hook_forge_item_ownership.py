"""Two boxes share one bot account; each works only on the merge requests and issues its `factory::` label marks."""

import os
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from teatree.backends.gitlab.api import ProjectInfo
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.backend_protocols import IssueResolutionSpec, PullRequestSpec
from teatree.core.models import IncomingEvent, PullRequest, Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.core.views._gitlab_poll_payload import merge_request_payload
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.scanners.gitlab_approvals import GitLabApprovalsScanner
from teatree.loop.scanners.incoming_events import IncomingEventsScanner
from teatree.loop.scanners.mr_triage_scan import MrTriageScanner
from teatree.loop.scanners.my_prs import MyPrsScanner
from teatree.loop.scanners.pr_sweep_gitlab import GlabPrApiClient
from teatree.loop.scanners.self_pr_gitlab import GitLabSelfPrApi
from teatree.merge_gates.own_mr_merge import OwnMrMergeScanner
from teatree.merge_gates.own_mr_scope import factory_prefixes
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.factory_presence import intake_refusal
from teatree.types import RawAPIDict
from tests._factory_label_forge_kit import BILLINGAPI

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("factory_scene")]

_BOT = "factory-bot"
_SLUG = BILLINGAPI


def _mr(iid: int, **fields: object) -> RawAPIDict:
    return {
        "iid": iid,
        "project_id": 1,
        "web_url": f"https://gitlab.com/{_SLUG}/-/merge_requests/{iid}",
        "title": f"MR {iid}",
        "sha": f"{iid:040d}",
        "author": {"username": _BOT},
        "head_pipeline": {"status": "failed"},
        **fields,
    }


_VM_BOX_MR = _mr(1, labels=["factory::vm-box"])
_KUBE_BOX_MR = _mr(2, labels=["factory::kube-box", "backend"])
_UNMARKED_MR = _mr(3, labels=["backend"])
_UNREAD_MR = _mr(4)
_CONTESTED_MR = _mr(5, labels=["factory::vm-box", "factory::kube-box"])
_LISTED = [_VM_BOX_MR, _KUBE_BOX_MR, _UNMARKED_MR, _UNREAD_MR, _CONTESTED_MR]
_OWNED_BY = {
    "vm-box": {_VM_BOX_MR["web_url"], _UNMARKED_MR["web_url"]},
    "kube-box": {_KUBE_BOX_MR["web_url"]},
}
#: In stealth no box label is written, so the unlabelled item is the instance's whatever its name says.
_OWNED_IN_STEALTH = {
    "": {_UNMARKED_MR["web_url"]},
    "kube-box": {_KUBE_BOX_MR["web_url"], _UNMARKED_MR["web_url"]},
}


@pytest.fixture(autouse=True)
def _the_bot_is_declared() -> Iterator[None]:
    with patch("teatree.source_activity.actors.declared_identities_for_url", return_value=(_BOT,)):
        yield


@contextmanager
def _box(name: str, *, stealth: bool = False) -> Generator[None]:
    with (
        patch.object(get_overlay(FACTORY_OVERLAY).config, "factory_instance_name", name),
        patch.dict(os.environ, {MODE_SETTING: "personal"} if stealth else {}),
    ):
        yield


def _host() -> MagicMock:
    host = MagicMock()
    host.current_user.return_value = _BOT
    host.get_repo.return_value = {"id": 1}
    host.list_my_prs.return_value = _LISTED
    host.list_prs.return_value = _LISTED
    host.get_pr_diff.return_value = [{"new_path": "src/app.py"}]
    host.list_pr_discussions.return_value = []
    return host


def _urls(signals: list) -> set[str]:
    return {str(signal.payload.get("url") or signal.payload.get("pr_url")) for signal in signals}


def _my_prs(host: MagicMock) -> set[str]:
    return _urls(MyPrsScanner(host=host, identities=(_BOT,), overlay_name=FACTORY_OVERLAY).scan())


def _gitlab_approvals(host: MagicMock) -> set[str]:
    scanner = GitLabApprovalsScanner(host=host, identities=(_BOT,), allowed_url_prefixes=factory_prefixes())
    return {str(pr["web_url"]) for pr in scanner._collect_unique_prs((_BOT,))}


def _mr_triage(host: MagicMock) -> set[str]:
    return set(MrTriageScanner(host=host, identities=(_BOT,), overlay_name=FACTORY_OVERLAY)._collect((_BOT,)))


def _own_mr_merge(host: MagicMock) -> set[str]:
    return set(OwnMrMergeScanner._listed(host, (_BOT,), factory_prefixes()))


def _self_pr_review(host: MagicMock) -> set[str]:
    with (
        patch("teatree.loop.scanners.self_pr_gitlab.get_backend_provider") as provider,
        patch("teatree.loop.scanners.self_pr_gitlab.CodeHostQuery"),
        patch.object(get_overlay(FACTORY_OVERLAY), "self_review_author", lambda _host: _BOT),
    ):
        provider.return_value.build_gitlab_host.return_value = host
        return {pr.url for pr in GitLabSelfPrApi().list_open_self_prs(slug=_SLUG)}


def _pr_sweep(host: MagicMock) -> set[str]:
    with patch("teatree.loop.scanners.pr_sweep_gitlab.get_backend_provider") as provider:
        provider.return_value.build_gitlab_host.return_value = host
        return {pr.url for pr in GlabPrApiClient().list_open_prs(slug=_SLUG)}


_SCANNERS: dict[str, Callable[[MagicMock], set[str]]] = {
    "my_prs": _my_prs,
    "gitlab_approvals": _gitlab_approvals,
    "mr_triage": _mr_triage,
    "own_mr_merge": _own_mr_merge,
    "self_pr_review": _self_pr_review,
    "pr_sweep": _pr_sweep,
}


def _issue(iid: int, labels: list[str], *, slug: str = _SLUG, assignees: tuple[str, ...] = ()) -> RawAPIDict:
    return {
        "iid": iid,
        "web_url": f"https://gitlab.com/{slug}/-/issues/{iid}",
        "state": "opened",
        "author": {"username": "the-owner"},
        "labels": ["backend", *labels],
        "assignees": [{"username": name} for name in assignees],
    }


def _event(payload: RawAPIDict, key: str) -> IncomingEvent:
    return IncomingEvent.objects.create(
        source=IncomingEvent.Source.GITLAB,
        idempotency_key=f"gitlab:{key}",
        actor="the-owner",
        channel_ref=_SLUG,
        body="please fix the failing test",
        payload_json={"project": {"web_url": f"https://gitlab.com/{_SLUG}"}, **payload},
    )


def _handled(event: IncomingEvent) -> bool:
    with patch.object(IncomingEventsScanner, "_execute", return_value=None) as execute:
        IncomingEventsScanner()._handle(event)
    return execute.called


def _created(write: Callable[[GitLabCodeHost], object]) -> str:
    client = MagicMock()
    client.post_json.return_value = {"web_url": "https://gitlab.com/x/-/issues/1"}
    client.get_json.return_value = {"path_with_namespace": _SLUG}
    host = GitLabCodeHost(client=client)
    with patch.object(host, "_resolve_project", return_value=ProjectInfo(1, _SLUG, "billingapi")):
        write(host)
    return str(client.post_json.call_args.args[1]["labels"])


_WRITES: dict[str, Callable[[GitLabCodeHost], object]] = {
    "merge request": lambda host: host.create_pr(
        PullRequestSpec(repo=_SLUG, branch="b", title="t", description="d", labels=["backend"])
    ),
    "issue": lambda host: host.create_issue(repo=_SLUG, title="t", body="b", labels=["nit", "backend"]),
    "issue resolving a thread": lambda host: host.create_issue_resolving_threads(
        IssueResolutionSpec(repo=_SLUG, title="t", body="b", labels=("nit",), merge_request_iid=3, thread_id="x")
    ),
}


def _routed_to_the_vm_box(host: GitLabCodeHost) -> object:
    return host.create_issue(repo=_SLUG, title="t", body="b", labels=["factory::vm-box"])


class TestHookForgeItemOwnership:
    @pytest.mark.parametrize("box", ["vm-box", "kube-box"])
    @pytest.mark.parametrize("scanner", _SCANNERS)
    def test_a_box_takes_its_own_labelled_mr_and_the_unmarked_owner_takes_the_unlabelled_one(
        self, box: str, scanner: str
    ) -> None:
        with _box(box):
            assert _SCANNERS[scanner](_host()) == _OWNED_BY[box]

    @pytest.mark.parametrize("scanner", _SCANNERS)
    def test_without_the_overlay_hook_the_other_boxs_mr_is_taken(self, scanner: str) -> None:
        with _box("vm-box"), patch.object(get_overlay(FACTORY_OVERLAY), "owns_forge_item", None):
            assert _KUBE_BOX_MR["web_url"] in _SCANNERS[scanner](_host())

    @pytest.mark.parametrize("box", _OWNED_IN_STEALTH)
    @pytest.mark.parametrize("scanner", _SCANNERS)
    def test_in_stealth_the_box_takes_the_unlabelled_mr_and_its_own_labelled_one(self, box: str, scanner: str) -> None:
        with _box(box, stealth=True):
            assert _SCANNERS[scanner](_host()) == _OWNED_IN_STEALTH[box]

    def test_a_box_with_no_name_takes_no_mr(self) -> None:
        with _box(""):
            assert _my_prs(_host()) == set()

    @pytest.mark.parametrize(
        ("box", "owned"),
        [
            ("kube-box", {_KUBE_BOX_MR["web_url"], _UNMARKED_MR["web_url"]}),
            ("vm-box", {_VM_BOX_MR["web_url"]}),
        ],
    )
    def test_the_unmarked_owner_setting_moves_the_unlabelled_mr_to_the_box_it_names(
        self, box: str, owned: set[str]
    ) -> None:
        with _box(box), patch.object(get_overlay(FACTORY_OVERLAY).config, "factory_unmarked_owner", "kube-box"):
            assert _my_prs(_host()) == owned

    @pytest.mark.parametrize(
        ("box", "labels", "admitted"),
        [
            ("vm-box", [], True),
            ("kube-box", [], False),
            ("kube-box", ["factory::kube-box"], True),
            ("vm-box", ["factory::kube-box"], False),
            ("vm-box", ["factory::parked"], True),
            ("vm-box", ["factory::vm-box", "factory::kube-box"], False),
            ("kube-box", ["factory::vm-box", "factory::kube-box"], False),
        ],
    )
    def test_intake_admits_an_issue_only_on_the_box_that_owns_it(
        self, box: str, labels: list[str], *, admitted: bool
    ) -> None:
        with _box(box):
            refusal = intake_refusal(_issue(7, labels), FACTORY_OVERLAY)

        assert (refusal == "") is admitted, refusal

    def test_an_unlabelled_issue_refused_on_the_kube_box_names_the_setting_that_decides(self) -> None:
        with _box("kube-box"):
            refusal = intake_refusal(_issue(7, []), FACTORY_OVERLAY)

        assert "factory_unmarked_owner" in refusal

    @pytest.mark.parametrize(
        ("box", "labels", "handled"),
        [
            ("vm-box", [{"title": "factory::vm-box"}], True),
            ("vm-box", [{"title": "factory::kube-box"}], False),
            ("kube-box", [{"title": "factory::kube-box"}], True),
            ("kube-box", [], False),
            ("vm-box", [], True),
        ],
    )
    def test_a_note_on_an_mr_is_handled_only_by_the_box_that_owns_the_mr(
        self, box: str, labels: list[RawAPIDict], *, handled: bool
    ) -> None:
        note = {"object_kind": "note", "merge_request": {"url": _KUBE_BOX_MR["web_url"], "labels": labels}}

        with _box(box):
            assert _handled(_event(note, f"note-{box}-{len(labels)}")) is handled

    @pytest.mark.parametrize(
        ("box", "handled"),
        [("kube-box", True), ("vm-box", False)],
    )
    def test_a_polled_merge_request_change_is_handled_only_by_the_box_its_labels_name_whether_or_not_it_is_tracked(
        self, box: str, *, handled: bool
    ) -> None:
        project = {"id": 1, "path_with_namespace": _SLUG}
        payload = merge_request_payload(project, _KUBE_BOX_MR, action="update")

        with _box(box):
            assert _handled(_event(payload, f"poll-{box}")) is handled

    def test_a_note_whose_mr_labels_were_not_sent_is_handled_only_where_the_mr_is_tracked(self) -> None:
        note = {"object_kind": "note", "merge_request": {"url": _UNMARKED_MR["web_url"]}}
        with _box("vm-box"):
            assert _handled(_event(note, "untracked")) is False
            ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY)
            PullRequest.objects.create(
                ticket=ticket, overlay=FACTORY_OVERLAY, url=_UNMARKED_MR["web_url"], repo=_SLUG, iid="3"
            )
            assert _handled(_event(note, "tracked")) is True

    @pytest.mark.parametrize("write", _WRITES)
    def test_every_merge_request_and_issue_the_box_files_carries_its_label_once(self, write: str) -> None:
        with _box("kube-box"):
            labels = _created(_WRITES[write]).split(",")

        assert labels.count("factory::kube-box") == 1

    @pytest.mark.parametrize("write", _WRITES)
    def test_in_stealth_nothing_the_box_files_carries_a_box_label(self, write: str) -> None:
        with _box("kube-box", stealth=True):
            assert "factory::" not in _created(_WRITES[write])

    def test_a_box_with_no_name_files_without_a_box_label(self) -> None:
        with _box(""):
            assert "factory::" not in _created(_WRITES["issue"])

    def test_an_issue_routed_to_another_box_keeps_that_box_label_alone(self) -> None:
        with _box("kube-box"):
            assert _created(_routed_to_the_vm_box) == "factory::vm-box"
