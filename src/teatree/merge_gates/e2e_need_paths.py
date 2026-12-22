"""The path rules for customer-display impact: certainly visible, certainly not, or unsure.

A changed path is certainly visible (a template, a style sheet, a route), certainly not (a spec, a migration, CI,
documentation, the e2e suite's markdown), or left to a recorded assessment because no glob can judge it (frontend
application logic). ``VISUAL_QA_GLOBS`` is the single source of the screenshot targets; the verdict is derived from
it, so the two cannot disagree.
"""

from teatree.core.evidence.e2e_need import E2eNeed
from teatree.utils.prek_config import PREK_CONFIG_NAMES
from teatree.visual_qa import matches_triggers

#: Paths whose change drives a screenshot run, and so is display-impacting by construction.
VISUAL_QA_GLOBS = (
    "*.html",
    "*.scss",
    "*.css",
    "*.component.ts",
    "*.module.ts",
    "*.routes.ts",
    "*.routing.ts",
    "**/i18n/*.json",
    "**/assets/**",
)

#: Frontend application logic: whether it changes what a person sees is left to a recorded assessment.
FRONTEND_LOGIC_GLOBS = ("*.ts",)
#: Pages and components a project writes in another language than Angular's; what they show is visible.
FRONTEND_PAGE_GLOBS = ("*.js", "*.mjs", "*.jsx", "*.tsx", "*.vue", "*.svelte")
_UNIT_TEST_GLOBS = tuple(
    f"*.{kind}.{language}" for kind in ("spec", "test") for language in ("ts", "tsx", "js", "mjs", "jsx")
)
CERTAIN_VISIBLE_GLOBS = tuple(glob for glob in VISUAL_QA_GLOBS if glob not in {"*.component.ts", "*.module.ts"})

#: The e2e suite ships to no customer, but only a run of the suite proves a change to it; its markdown needs none.
E2E_SUITE_GLOBS = ("e2e/*", "*/e2e/*")
#: A Playwright spec, or a test file of a pytest suite.
E2E_SPEC_GLOBS = tuple(
    f"{suite}{spec}" for suite in ("e2e/", "*/e2e/") for spec in ("*.spec.ts", "test_*.py", "*/test_*.py")
)
FRONTEND_SOURCE_GLOBS = (*VISUAL_QA_GLOBS, *FRONTEND_LOGIC_GLOBS, *FRONTEND_PAGE_GLOBS)

#: Paths that ship to no customer display; every other path, an unanticipated one included, is display-impacting.
#: ``fnmatch``'s ``*`` crosses ``/``, so the CI entries are keyed on the CI file types, never on a whole subtree.
NON_IMPACTING_GLOBS = (
    "*/test_*.py",
    "test_*.py",
    "*/tests/*",
    "*_test.py",
    "*/migrations/*.py",
    "*.md",
    "*/tooling/*",
    "tooling/*",
    *_UNIT_TEST_GLOBS,
    ".github/workflows/*.yml",
    ".github/workflows/*.yaml",
    ".gitlab-ci.yml",
    "*/.gitlab-ci.yml",
    "ci/*.yml",
    "ci/*.yaml",
    "*/ci/*.yml",
    "*/ci/*.yaml",
    "scripts/ci/*.py",
    "scripts/ci/*.sh",
    "scripts/ci/*.yml",
    "*/scripts/ci/*.py",
    "*/scripts/ci/*.sh",
    "*/scripts/ci/*.yml",
    ".gitignore",
    "*/.gitignore",
    *PREK_CONFIG_NAMES,
    *(f"*/{name}" for name in PREK_CONFIG_NAMES),
)


def _matches(path: str, globs: tuple[str, ...]) -> bool:
    return bool(matches_triggers([path], globs))


def path_e2e_need(path: str) -> E2eNeed:
    """The verdict for one changed path.

    The e2e suite's own files need a run, its markdown excepted. A path a visual glob names is visible and no
    non-impacting glob masks it, except a component or a module, which only an assessment can judge; then the
    non-impacting globs; a remaining frontend ``.ts`` is unsure; every other path is visible.
    """
    if _matches(path, E2E_SUITE_GLOBS):
        return E2eNeed.NO if path.endswith(".md") else E2eNeed.YES
    if _matches(path, CERTAIN_VISIBLE_GLOBS):
        return E2eNeed.YES
    if _matches(path, VISUAL_QA_GLOBS):
        return E2eNeed.UNCERTAIN
    if _matches(path, NON_IMPACTING_GLOBS):
        return E2eNeed.NO
    return E2eNeed.UNCERTAIN if _matches(path, FRONTEND_LOGIC_GLOBS) else E2eNeed.YES


def classify_e2e_need(changed_files: list[str]) -> E2eNeed:
    """YES when any path is visible, else UNCERTAIN when any is unsure, else NO (an empty diff included)."""
    needs = {path_e2e_need(path) for path in changed_files}
    if E2eNeed.YES in needs:
        return E2eNeed.YES
    return E2eNeed.UNCERTAIN if E2eNeed.UNCERTAIN in needs else E2eNeed.NO


def e2e_specs_to_run(changed_files: list[str]) -> tuple[str, ...]:
    return tuple(sorted(set(matches_triggers(changed_files, E2E_SPEC_GLOBS))))


def frontend_source_changed(changed_files: list[str]) -> bool:
    """Whether a changed path is shipped frontend source: a template, a style, state, a service or a component."""
    return any(
        not _matches(path, E2E_SUITE_GLOBS) and path_e2e_need(path) is not E2eNeed.NO
        for path in matches_triggers(changed_files, FRONTEND_SOURCE_GLOBS)
    )
