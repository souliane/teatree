"""A hook runs in the worker on JSON the slot wrote, so the paths and the session name in it are checked before it reads them."""

import json
from pathlib import Path

import pytest

from teatree.agent_sandbox.hook_input import HookRoots, screen_hook_input


@pytest.fixture
def roots(tmp_path: Path) -> HookRoots:
    workspaces, projects = tmp_path / "workspaces", tmp_path / "projects"
    workspaces.mkdir()
    projects.mkdir()
    return HookRoots(workspaces=workspaces, transcripts=(projects,))


def _screened(payload: object, roots: HookRoots) -> object:
    return json.loads(screen_hook_input(json.dumps(payload).encode(), roots))


class TestWhatAHookIsGiven:
    def test_a_payload_whose_paths_and_session_are_the_runs_own_arrives_unchanged(
        self, roots: HookRoots, tmp_path: Path
    ) -> None:
        payload = {
            "session_id": "0f1e2d3c-aaaa-bbbb-cccc-123456789abc",
            "cwd": str(tmp_path / "workspaces" / "ticket" / "repo"),
            "transcript_path": str(tmp_path / "projects" / "repo" / "0f1e.jsonl"),
            "hook_event_name": "Stop",
            "tool_input": {"file_path": "/anywhere/the/tool/names"},
        }

        assert _screened(payload, roots) == payload

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("cwd", "/home/factory/.local/share/teatree"),
            ("transcript_path", "/home/factory/.local/share/teatree/factory-agent/trust.key"),
            ("transcript_path", "{tmp}/projects/../../etc/passwd"),
            ("session_id", "../../../home/factory/.ssh/id_ed25519"),
            ("session_id", "a/b"),
            ("session_id", ""),
        ],
    )
    def test_a_path_or_session_name_that_points_outside_the_run_is_dropped_and_the_rest_is_kept(
        self, roots: HookRoots, tmp_path: Path, key: str, value: str
    ) -> None:
        payload = {"hook_event_name": "Stop", key: value.replace("{tmp}", str(tmp_path))}

        assert _screened(payload, roots) == {"hook_event_name": "Stop"}

    def test_a_link_inside_the_workspaces_that_leads_out_of_them_is_followed_before_the_check(
        self, roots: HookRoots, tmp_path: Path
    ) -> None:
        link = tmp_path / "workspaces" / "innocent"
        link.symlink_to("/home")

        assert _screened({"cwd": str(link)}, roots) == {}

    @pytest.mark.parametrize("raw", [b"", b"not json", b"[1, 2]", b'"text"'])
    def test_input_that_is_not_a_json_object_is_left_for_the_hook_to_reject(self, roots: HookRoots, raw: bytes) -> None:
        assert screen_hook_input(raw, roots) == raw

    def test_with_no_transcripts_root_a_transcript_is_acceptable_only_under_the_workspaces(
        self, tmp_path: Path
    ) -> None:
        roots = HookRoots(workspaces=tmp_path)
        inside = {"transcript_path": str(tmp_path / "t.jsonl")}

        assert _screened(inside, roots) == inside
        assert _screened({"transcript_path": "/etc/passwd"}, roots) == {}
