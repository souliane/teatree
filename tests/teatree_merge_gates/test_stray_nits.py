"""The factory's nit threads still open on the owner's own merge request resolve with no code change."""

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import Task
from teatree.core.review.nit_lane import NitLaneError, NitPoint, nit_point_marker
from teatree.merge_gates.stray_nits import settle_stray_nits, stray_nit_threads

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest

_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/12"
_MARKED = f"Nit: Rename the helper\n{nit_point_marker(_MR, 'a' * 40, NitPoint('src/x.py', 3, 'Rename the helper'))}"


def _thread(thread_id: str, body: str, *, resolved: bool = False) -> dict[str, object]:
    return {"id": thread_id, "notes": [{"body": body, "resolvable": True, "resolved": resolved}]}


def _merge_request(*threads: dict[str, object]) -> "GitLabMergeRequest":
    return cast("GitLabMergeRequest", SimpleNamespace(url=_MR, discussions=lambda: list(threads)))


_HOST = cast("CodeHostBackend", object())


def test_only_the_open_threads_carrying_a_factory_nit_are_stray() -> None:
    discussions = [
        _thread("ours-open", _MARKED),
        _thread("ours-resolved", _MARKED, resolved=True),
        _thread("colleague", "Blocker: the retry never stops"),
        {**_thread("answered", _MARKED), "notes": [{"body": _MARKED}, {"body": "why?", "resolvable": True}]},
    ]

    assert stray_nit_threads(discussions) == ("ours-open",)


def test_a_stealth_marker_is_found_too() -> None:
    with patch("teatree.visibility.stealth", return_value=True):
        stealth_marked = f"Nit: x\n{nit_point_marker(_MR, 'b' * 40, NitPoint('y.py', 1, 'x'))}"

    assert stray_nit_threads([_thread("t", stealth_marked)]) == ("t",)


class TestStrayNitThreadsResolveWithNoFixRound(TestCase):
    def test_they_resolve_and_no_fix_round_is_queued(self) -> None:
        with patch("teatree.merge_gates.stray_nits.resolve_fixed_nit_threads") as resolve:
            signal = settle_stray_nits(_merge_request(_thread("t1", _MARKED), _thread("t2", "a colleague's")), _HOST)

        assert signal is None
        resolve.assert_called_once_with(_HOST, _MR, ("t1",))
        assert not Task.objects.filter(phase="coding").exists()

    def test_nothing_is_resolved_when_no_factory_nit_thread_is_open(self) -> None:
        with patch("teatree.merge_gates.stray_nits.resolve_fixed_nit_threads") as resolve:
            assert settle_stray_nits(_merge_request(_thread("t1", _MARKED, resolved=True)), _HOST) is None

        resolve.assert_not_called()

    def test_a_refused_resolution_is_reported_and_still_starts_no_fix_round(self) -> None:
        with patch("teatree.merge_gates.stray_nits.resolve_fixed_nit_threads", side_effect=NitLaneError("refused")):
            signal = settle_stray_nits(_merge_request(_thread("t1", _MARKED)), _HOST)

        assert signal is not None
        assert signal.kind == "factory_followup.nit_resolve_failed"
        assert not Task.objects.filter(phase="coding").exists()


@pytest.mark.parametrize("body", ["Nit: no marker here", "<!-- t3-nit-point:short -->"])
def test_a_thread_without_a_full_nit_marker_is_left_alone(body: str) -> None:
    assert stray_nit_threads([_thread("t", body)]) == ()
