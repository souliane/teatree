"""Every artifact a workflow uploads expires after a week, from one anchored value per workflow."""

import re

from tests._ci_workflows import REPO_ROOT, jobs, load_workflow, steps, workflow_paths

RETENTION_DAYS = 7
_UPLOAD_ACTION = "actions/upload-artifact@"
_LITERAL_RETENTION = re.compile(r"^\s*retention-days:\s*(?:&[\w-]+\s+)?\d+\s*$", re.MULTILINE)


def _uploads() -> dict[str, dict]:
    return {
        f"{path.name}:{name}#{index}": step.get("with", {})
        for path in workflow_paths()
        for name, job in jobs(load_workflow(path)).items()
        for index, step in enumerate(steps(job))
        if str(step.get("uses", "")).startswith(_UPLOAD_ACTION)
    }


def test_every_uploaded_artifact_expires_after_a_week() -> None:
    uploads = _uploads()

    assert uploads
    assert {name: inputs.get("retention-days") for name, inputs in uploads.items()} == dict.fromkeys(
        uploads, RETENTION_DAYS
    )


def test_each_workflow_spells_the_retention_once() -> None:
    literals = {path.name: len(_LITERAL_RETENTION.findall((REPO_ROOT / path).read_text())) for path in workflow_paths()}

    assert {name: count for name, count in literals.items() if count > 1} == {}
