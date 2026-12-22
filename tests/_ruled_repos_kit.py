"""The ruled repositories the suite stands for: a product, its client and its translations, with invented CI files.

The built-in default declares none, so the suite marks these colleague repositories in the pinned row for every test.
"""

import pytest

from tests._declared_repos import mark_actions

PRODUCT = "example-group/example-product"
CLIENT = "example-group/example-client"
TRANSLATIONS = "example-group/example-translations"

_SHARED = "  - project: 'example-group/shared-ci'\n    file: 'shared/ci.yml'\n"

#: Each project's CI files and their include stanzas; the files of a project are its protected row.
CI_FILES: dict[str, dict[str, str]] = {
    PRODUCT: {
        ".gitlab-ci.yml": (
            "include:\n  - ci/build.yml\n  - ci/deploy.yml\n" + _SHARED + "  - local: 'ci/security.yml'\n"
            "    rules:\n      - if: $CI_COMMIT_TAG\n  - template: 'SAST.gitlab-ci.yml'\n"
        ),
        "ci/build.yml": "",
        "ci/deploy.yml": "",
        "ci/security.yml": "",
    },
    CLIENT: {
        ".gitlab-ci.yml": (
            "include:\n  - local: 'ci/e2e.yml'\n    rules:\n      - if: '$RUN_BROWSER_TESTS == \"yes\"'\n"
            "  - local: 'ci/main.yml'\n  - local: 'ci/security.yml'\n"
        ),
        "ci/e2e.yml": "include:\n  - local: 'ci/common.yml'\n",
        "ci/main.yml": "include:\n  - local: 'ci/common.yml'\nstages: [build]\ninclude:\n  - '/e2e/build.yml'\n",
        "ci/common.yml": "include:\n" + _SHARED,
        "ci/security.yml": "",
        "e2e/build.yml": "",
    },
    TRANSLATIONS: {".gitlab-ci.yml": "include:\n" + _SHARED},
}
SCENE_RULED_CI_FILES = {project: frozenset(files) for project, files in CI_FILES.items()}


#: The colleague flags of the scene's ruled repositories, as an instance's ``repos`` row states them.
SCENE_COLLEAGUES = {
    project: {"product_workflow": True, "protected_ci_files": sorted(files)}
    for project, files in SCENE_RULED_CI_FILES.items()
}


def declare_ruled(monkeypatch: pytest.MonkeyPatch) -> None:
    mark_actions(monkeypatch, SCENE_COLLEAGUES, remove=("change_ci", "write_repository"))


@pytest.fixture(autouse=True)
def _the_scene_repos_are_ruled(monkeypatch: pytest.MonkeyPatch) -> None:
    declare_ruled(monkeypatch)
