from pathlib import Path

import pytest
from django.test import TestCase

from teatree.agents.docs_refresh_input import batch_for_task, docs_refresh_phase_lines
from teatree.core.models import Session, Task, Ticket
from teatree.docs_refresh_batch import build_batch
from teatree.quality.docs_history import stale_pages
from tests._docs_refresh import make_mapped_repository
from tests._git_repo import run_git


class TestDocsRefreshInput(TestCase):
    @pytest.fixture(autouse=True)
    def _fixture_root(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path

    def test_prompt_reads_durable_batch_and_demands_normal_plan(self) -> None:
        repository = make_mapped_repository(self.tmp_path)
        batch = build_batch(repository, stale_pages(repository))
        ticket = Ticket.objects.create(
            overlay="example",
            issue_url=f"docs-refresh://example/{batch['batch_id']}",
            extra={"docs_refresh_batch": batch},
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="docs_refresh")
        prompt = "\n".join(docs_refresh_phase_lines(task))
        assert batch["main_sha"] in prompt
        assert f"project:docs-refresh/{batch['batch_id']}" in prompt
        assert "record a normal adequate plan" in prompt
        assert "writing-docs in refresh mode" in prompt
        assert task.result_artifact_path == ""
        assert batch_for_task(task, root=repository) == batch
        run_git(repository, "remote", "set-url", "origin", "https://github.com/other/project.git")
        with pytest.raises(ValueError, match="repository"):
            batch_for_task(task, root=repository)
        run_git(repository, "remote", "set-url", "origin", "https://github.com/example/project.git")
        mapping = repository / "docs/docs-map.toml"
        mapping.write_text(mapping.read_text().replace('summary = "Example"', 'summary = "Changed"'))
        with pytest.raises(ValueError, match="selection changed"):
            batch_for_task(task, root=repository)

    def test_missing_batch_refuses_prompt(self) -> None:
        self._invalid_batch({})

    def test_invalid_batch_refuses_prompt(self) -> None:
        self._invalid_batch({"docs_refresh_batch": {"version": 1}})

    def _invalid_batch(self, extra: dict) -> None:
        ticket = Ticket.objects.create(overlay="example", issue_url="docs-refresh://example/batch", extra=extra)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="docs_refresh")
        with pytest.raises(ValueError, match=r"batch|refresh"):
            batch_for_task(task)
        with pytest.raises(ValueError, match=r"batch|refresh"):
            docs_refresh_phase_lines(task)
