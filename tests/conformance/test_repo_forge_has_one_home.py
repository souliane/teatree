"""Which forge serves a repository, and which overlay host reads it: ``core/forge_host_factory.py`` answers both."""

import ast

from tests.conformance._src_tree import package_modules

HOME = "core/forge_host_factory.py"
QUESTIONS = frozenset({"ref_forge", "host_serving", "code_host_serving"})
#: The one place a slug's declared forge is read outside the merge gate, which keeps its own refusing reading.
SCOPE_READERS = frozenset({HOME, "core/merge/host_kind.py"})
#: Each surface that reads a repository named by a slug or a link, which once took the overlay's first host for it.
SURFACES = frozenset(
    {
        "smoke/smoke_status.py",
        "smoke/smoke_stuck_ticket.py",
        "seam_default/followup_jobs.py",
        "loop/scanners/review_ask_gate.py",
        "core/gates/review_request_authorship.py",
        "core/gates/review_request_draft_gate.py",
        "core/gates/review_request_batch_gate.py",
        "core/management/commands/_review_request_ticket_gates.py",
        "seam_default/overlay.py",
        "forge_client/trusted_forge.py",
        "backends/apps.py",
        "backends/github/project_audience.py",
        "approvals/owner_reviewer.py",
        "colleague_review/review_rerequest.py",
        "merge_gates/own_mr_merge.py",
    }
)
FOLLOWUP_JOBS = "seam_default/followup_jobs.py"
#: The follow-up scanners that act on merge requests: each is handed every host and picks one per item through the home.
HOST_PICKING_SCANNERS = {
    "approvals/owner_reviewer.py": "OwnerReviewerScanner",
    "colleague_review/review_rerequest.py": "ReviewReRequestScanner",
    "merge_gates/own_mr_merge.py": "OwnMrMergeScanner",
}


def _called(tree: ast.Module) -> set[str]:
    return {
        node.func.id if isinstance(node.func, ast.Name) else node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name | ast.Attribute)
    }


def _definitions(modules: dict[str, ast.Module]) -> list[tuple[str, str]]:
    return sorted(
        (node.name, relative)
        for relative, tree in modules.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name in QUESTIONS
    )


def test_each_question_is_defined_once_in_the_home() -> None:
    assert _definitions(package_modules()) == sorted((name, HOME) for name in QUESTIONS)


def test_a_second_definition_beside_the_home_is_seen() -> None:
    planted = ast.parse("def ref_forge(ref):\n    return ''\n")

    assert _definitions({"example/planted.py": planted}) == [("ref_forge", "example/planted.py")]


def test_only_the_home_and_the_merge_gate_read_a_slugs_declared_forge() -> None:
    readers = {relative for relative, tree in package_modules().items() if "declared_scope_forge" in _called(tree)}

    assert readers <= SCOPE_READERS


def test_every_surface_reads_through_the_home_and_none_takes_the_first_host() -> None:
    modules = package_modules()

    assert {surface for surface in SURFACES if "code_host_from_overlay" in _called(modules[surface])} == set()
    assert {surface for surface in SURFACES if not _called(modules[surface]) & QUESTIONS} == set()


def _reads_one_host(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Attribute) and node.attr == "host" for node in ast.walk(tree))


def _fields(tree: ast.Module, class_name: str) -> set[str]:
    return {
        statement.target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == class_name
        for statement in node.body
        if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name)
    }


def test_the_follow_up_jobs_hand_their_scanners_every_host_and_choose_none_themselves() -> None:
    modules = package_modules()

    assert not _reads_one_host(modules[FOLLOWUP_JOBS])
    assert {name for path, name in HOST_PICKING_SCANNERS.items() if "host" in _fields(modules[path], name)} == set()


def test_a_follow_up_job_that_takes_the_first_host_is_seen() -> None:
    assert _reads_one_host(ast.parse("def scanners(backend):\n    return Scanner(host=backend.host)\n"))
    assert _fields(ast.parse("class Scanner:\n    host: object\n"), "Scanner") == {"host"}
