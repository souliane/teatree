"""The one transcript listing: every root is a test temp dir, and every file carries its session."""

import os
from pathlib import Path

import pytest

from teatree.loops.dream import transcript_files
from teatree.loops.dream.transcript_files import (
    TranscriptKind,
    TranscriptRoot,
    TranscriptRoots,
    default_task_output_roots,
)

SESSION = "11111111-2222-3333-4444-555555555555"


def _touch(path: Path, text: str = "{}\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestEveryRootIsATestTempDir:
    def test_the_default_roots_resolve_under_the_test_temp_dir(self, tmp_path: Path) -> None:
        roots = TranscriptRoots.default()

        listed = [roots.projects_dir, *roots.task_output_roots]
        assert all(path is not None and path.is_relative_to(tmp_path) for path in listed), listed

    def test_the_task_output_bases_resolve_under_the_test_temp_dir(self, tmp_path: Path) -> None:
        for base in ("tmp", "var-tmp"):
            (tmp_path / "transcript-roots" / base / f"claude-{os.geteuid()}").mkdir(parents=True)

        found = default_task_output_roots()

        assert len(found) == 2
        assert all(path.is_relative_to(tmp_path) for path in found)


class TestTheListing:
    def test_each_file_has_its_kind_its_root_and_the_session_it_belongs_to(self, tmp_path: Path) -> None:
        roots = TranscriptRoots(
            projects_dir=tmp_path / "projects",
            task_output_roots=(tmp_path / "task-output",),
        )
        main = _touch(roots.projects_dir / "proj" / f"{SESSION}.jsonl")
        subagent = _touch(roots.projects_dir / "proj" / SESSION / "subagents" / "agent-a1.jsonl")
        nested = _touch(roots.projects_dir / "proj" / SESSION / "workflows" / "w" / "subagents" / "agent-b.jsonl")
        tool_result = _touch(roots.projects_dir / "proj" / SESSION / "tool-results" / "big.txt")
        task_output = _touch(tmp_path / "task-output" / "proj" / SESSION / "tasks" / "t1.output")
        _touch(roots.projects_dir / "proj" / "memory" / "feedback_rule.md")
        _touch(roots.projects_dir / "proj" / "not-a-session" / "subagents" / "agent-c.jsonl")

        listed = {item.path: item for item in transcript_files.transcript_files(roots)}

        claude_session = f"proj/{SESSION}"
        assert {path: (item.kind, item.root, item.session) for path, item in listed.items()} == {
            main: (TranscriptKind.MAIN, TranscriptRoot.PROJECTS, claude_session),
            subagent: (TranscriptKind.SUBAGENT, TranscriptRoot.PROJECTS, claude_session),
            nested: (TranscriptKind.SESSION_FILE, TranscriptRoot.PROJECTS, claude_session),
            tool_result: (TranscriptKind.SESSION_FILE, TranscriptRoot.PROJECTS, claude_session),
            task_output: (TranscriptKind.TASK_OUTPUT, TranscriptRoot.TASK_OUTPUT, claude_session),
        }
        assert listed[subagent].relative == f"proj/{SESSION}/subagents/agent-a1.jsonl"
        assert listed[task_output].relative == f"proj/{SESSION}/tasks/t1.output"
        assert {path for path, item in listed.items() if item.dreamable} == {main, subagent, task_output}

    def test_a_symlink_is_never_listed(self, tmp_path: Path) -> None:
        roots = TranscriptRoots(projects_dir=tmp_path / "projects")
        outside = _touch(tmp_path / "outside" / "notes.jsonl")
        (roots.projects_dir / "proj").mkdir(parents=True)
        (roots.projects_dir / "proj" / "link.jsonl").symlink_to(outside)
        (roots.projects_dir / "linked").symlink_to(outside.parent, target_is_directory=True)

        assert list(transcript_files.transcript_files(roots)) == []


class TestTaskOutputsAreListedThroughRealDirectoriesOnly:
    def test_a_symlinked_tasks_directory_is_not_followed(self, tmp_path: Path) -> None:
        task_root = tmp_path / "claude-501"
        outside = _touch(tmp_path / "outside" / "notes.output")
        session = task_root / "proj" / SESSION
        session.mkdir(parents=True)
        (session / "tasks").symlink_to(outside.parent, target_is_directory=True)
        roots = TranscriptRoots(projects_dir=tmp_path / "projects", task_output_roots=(task_root,))

        assert list(transcript_files.transcript_files(roots)) == []

    def test_a_symlinked_session_directory_is_not_followed(self, tmp_path: Path) -> None:
        task_root = tmp_path / "claude-501"
        outside = _touch(tmp_path / "outside" / SESSION / "tasks" / "notes.output")
        (task_root / "proj").mkdir(parents=True)
        (task_root / "proj" / SESSION).symlink_to(outside.parent.parent, target_is_directory=True)
        roots = TranscriptRoots(projects_dir=tmp_path / "projects", task_output_roots=(task_root,))

        assert list(transcript_files.transcript_files(roots)) == []


class TestASymlinkedRootIsNotFollowed:
    def test_a_projects_root_that_is_a_symlink_lists_nothing(self, tmp_path: Path) -> None:
        outside = _touch(tmp_path / "unrelated" / "p" / f"{SESSION}.jsonl")
        projects = tmp_path / "projects"
        projects.symlink_to(outside.parent.parent, target_is_directory=True)

        assert list(transcript_files.transcript_files(TranscriptRoots(projects_dir=projects))) == []

    def test_containment_refuses_a_root_that_is_a_symlink(self, tmp_path: Path) -> None:
        outside = _touch(tmp_path / "unrelated" / "notes.jsonl")
        root = tmp_path / "root"
        root.symlink_to(outside.parent, target_is_directory=True)

        assert not transcript_files.contained(root / "notes.jsonl", root)


class TestTaskOutputRoots:
    def test_both_tmp_and_var_tmp_roots_globbed_when_both_exist(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uid = os.geteuid()
        base_tmp = tmp_path / "tmp"
        base_var_tmp = tmp_path / "var_tmp"
        (base_tmp / f"claude-{uid}").mkdir(parents=True)
        (base_var_tmp / f"claude-{uid}").mkdir(parents=True)
        monkeypatch.setattr(transcript_files, "TASK_OUTPUT_TMP_BASES", (str(base_tmp), str(base_var_tmp)))

        roots = transcript_files.default_task_output_roots()

        assert roots == [base_tmp / f"claude-{uid}", base_var_tmp / f"claude-{uid}"]

    def test_only_existing_roots_are_returned(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        uid = os.geteuid()
        base_tmp = tmp_path / "tmp"
        base_var_tmp = tmp_path / "var_tmp"
        base_tmp.mkdir()  # base present but no claude-{uid} subdir under it
        (base_var_tmp / f"claude-{uid}").mkdir(parents=True)
        monkeypatch.setattr(transcript_files, "TASK_OUTPUT_TMP_BASES", (str(base_tmp), str(base_var_tmp)))

        roots = transcript_files.default_task_output_roots()

        assert roots == [base_var_tmp / f"claude-{uid}"]

    def test_roots_deduplicated_when_bases_resolve_to_the_same_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uid = os.geteuid()
        real_base = tmp_path / "real"
        (real_base / f"claude-{uid}").mkdir(parents=True)
        link_base = tmp_path / "link"
        link_base.symlink_to(real_base)
        monkeypatch.setattr(transcript_files, "TASK_OUTPUT_TMP_BASES", (str(real_base), str(link_base)))

        roots = transcript_files.default_task_output_roots()

        assert roots == [real_base / f"claude-{uid}"]
