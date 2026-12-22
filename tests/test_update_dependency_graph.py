"""The tach module graph is drawn into docs/dependency-graph.md, never into BLUEPRINT.md."""

import subprocess
from pathlib import Path
from unittest import mock

import pytest

from scripts.hooks import update_dependency_graph as hook
from scripts.hooks.generated_doc_staging import NO_STAGE_SETTING


@pytest.fixture
def fake_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(hook, "_repo_root", lambda: tmp_path)
    monkeypatch.setenv(NO_STAGE_SETTING, "1")
    blueprint = tmp_path / "docs/BLUEPRINT.md"
    blueprint.parent.mkdir()
    blueprint.write_text(
        "# BLUEPRINT\n\nSome prose.\n\n## Module Dependency Graph\n\n"
        "The graph is drawn into `docs/dependency-graph.md`.\n",
        encoding="utf-8",
    )
    return tmp_path


class TestDependencyGraphWritesToDedicatedFile:
    def test_graph_written_to_dedicated_file_not_blueprint(
        self,
        fake_repo: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        mermaid = "graph TD\n    A --> B"
        monkeypatch.setattr(hook, "_generate_mermaid", lambda: mermaid)
        monkeypatch.setattr(hook.subprocess, "run", mock.Mock(return_value=mock.Mock()))

        result = hook.main()

        assert result == 0
        graph_file = fake_repo / hook._GRAPH_FILE
        assert graph_file.exists(), f"{hook._GRAPH_FILE} was not created"
        content = graph_file.read_text(encoding="utf-8")
        assert "graph TD" in content
        assert "A --> B" in content

    def test_blueprint_does_not_contain_mermaid_after_update(
        self,
        fake_repo: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        mermaid = "graph TD\n    X --> Y"
        monkeypatch.setattr(hook, "_generate_mermaid", lambda: mermaid)
        monkeypatch.setattr(hook.subprocess, "run", mock.Mock(return_value=mock.Mock()))

        hook.main()

        blueprint = (fake_repo / "docs/BLUEPRINT.md").read_text(encoding="utf-8")
        assert "graph TD" not in blueprint, "mermaid diagram must NOT appear in BLUEPRINT.md"
        assert "X --> Y" not in blueprint

    def test_blueprint_size_unchanged_when_graph_grows(
        self,
        fake_repo: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Adding tach structure that grows the mermaid must not grow BLUEPRINT.md."""
        blueprint = fake_repo / "docs/BLUEPRINT.md"
        size_before = blueprint.stat().st_size

        large_mermaid = "graph TD\n" + "\n".join(f"    M{i} --> M{i + 1}" for i in range(50))
        monkeypatch.setattr(hook, "_generate_mermaid", lambda: large_mermaid)
        monkeypatch.setattr(hook.subprocess, "run", mock.Mock(return_value=mock.Mock()))

        hook.main()

        size_after = blueprint.stat().st_size
        assert size_after == size_before, (
            f"BLUEPRINT.md grew from {size_before} to {size_after} bytes — "
            "the mermaid graph must live in the dedicated file, not BLUEPRINT.md"
        )

    def test_no_mermaid_output_is_noop(
        self,
        fake_repo: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(hook, "_generate_mermaid", lambda: "")
        monkeypatch.setattr(hook.subprocess, "run", mock.Mock(return_value=mock.Mock()))

        result = hook.main()

        assert result == 0
        graph_file = fake_repo / hook._GRAPH_FILE
        assert not graph_file.exists()

    def test_graph_anchored_to_repo_root_not_cwd(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The graph is written under the repo root even when CWD differs."""
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.setattr(hook, "_repo_root", lambda: repo_root)
        monkeypatch.setenv(NO_STAGE_SETTING, "1")
        monkeypatch.chdir(elsewhere)
        monkeypatch.setattr(hook, "_generate_mermaid", lambda: "graph TD\n    A --> B")

        hook.main()

        assert (repo_root / hook._GRAPH_FILE).exists(), "graph must be written under the repo root"
        assert not (elsewhere / hook._GRAPH_FILE).exists(), "graph must NOT be written relative to CWD"


class TestTachFailureIsLoud:
    """A failed ``tach`` produces no stdout — the same shape as "nothing to draw".

    Read as a skip, it leaves the committed graph silently stale while the hook
    reports success, so the documentation-alignment gate certifies nothing.
    """

    def test_nonzero_tach_exit_fails_the_hook(self, fake_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            hook,
            "_run_tach",
            lambda: subprocess.CompletedProcess(args=["tach"], returncode=2, stdout="", stderr="tach: boom"),
        )

        result = hook.main()

        assert result == 1
        assert not (fake_repo / hook._GRAPH_FILE).exists()

    def test_nonzero_tach_exit_reports_the_diagnostics(
        self,
        fake_repo: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            hook,
            "_run_tach",
            lambda: subprocess.CompletedProcess(args=["tach"], returncode=2, stdout="", stderr="tach: boom"),
        )

        hook.main()

        assert "tach: boom" in capsys.readouterr().err

    def test_successful_tach_output_is_written(self, fake_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            hook,
            "_run_tach",
            lambda: subprocess.CompletedProcess(args=["tach"], returncode=0, stdout="graph TD\n  A --> B\n", stderr=""),
        )
        monkeypatch.setattr(hook.subprocess, "run", mock.Mock(return_value=mock.Mock()))

        assert hook.main() == 0
        assert "A --> B" in (fake_repo / hook._GRAPH_FILE).read_text(encoding="utf-8")


class TestRealBlueprintHasNoMermaid:
    """The committed BLUEPRINT.md must not contain the mermaid diagram; the graph is committed under docs/."""

    def test_blueprint_contains_no_mermaid_block(self) -> None:
        repo_root = hook._repo_root()
        blueprint = (repo_root / "docs/BLUEPRINT.md").read_text(encoding="utf-8")
        assert "<!-- tach-dependency-graph:start -->" not in blueprint, (
            "BLUEPRINT.md still contains the tach-dependency-graph markers — "
            "the mermaid diagram lives in docs/dependency-graph.md"
        )

    def test_the_graph_is_a_tracked_page_under_docs_and_not_at_the_root(self) -> None:
        tracked = subprocess.run(
            ["git", "-C", str(hook._repo_root()), "ls-files", "--", hook._GRAPH_FILE, "dependency-graph.md"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

        assert tracked.splitlines() == ["docs/dependency-graph.md"]


def test_fan_out_keeps_all_edges_and_leaves_labels_directions_and_isolated_nodes_literal(fake_repo: Path) -> None:
    original = (
        "graph TD\n"
        "    source --> first\n"
        "    source --> second\n"
        '    lone["An isolated label & escaped \\"quote\\" on a node"]\n'
        '    source -- "a labelled edge" --> other\n'
        "    other -.-> source\n"
        "    source --> first\n"
    )

    hook._write_graph_file(original.rstrip())
    text = (fake_repo / hook._GRAPH_FILE).read_text()

    assert "    source --> first & second\n" in text
    assert text.count("source --> first\n") == 1
    for unchanged in original.splitlines()[3:]:
        assert unchanged in text
    assert text.startswith("# Module Dependency Graph\n\n```mermaid\ngraph TD\n")
    assert hook._write_graph_file(original.rstrip()) is None
