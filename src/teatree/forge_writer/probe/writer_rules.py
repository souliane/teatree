"""The rows that ask whether the writer rules can hold on each ruled repository, read as the bot reads them."""

from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from teatree.box_probe.box_probe_rows import Row, State
from teatree.forge_identity.introspect import UNREADABLE_ERRORS, api_get, raw_file
from teatree.forge_writer.rules import ci_files, pipeline_files
from teatree.forge_writer.rules.ruled import declares_no_ci_files, ruled_ci_files
from teatree.ops.models import GitLabProject

READABLE_CHECK = "forge-writer:ci-files-readable"
COVERED_CHECK = "forge-writer:ci-files-covered"
CI_PATH_CHECK = "forge-writer:ci-config-path"
PROJECT_IDS_CHECK = "forge-writer:ruled-project-ids"
WRITER_RULES_CHECKS = (READABLE_CHECK, COVERED_CHECK, CI_PATH_CHECK, PROJECT_IDS_CHECK)


@dataclass(frozen=True, slots=True)
class RepositoryAnswer:
    project: str
    unreadable: str = ""
    project_id: int = 0
    ci_path: object = None
    closure: pipeline_files.IncludeClosure | None = None


class _UnreadableError(Exception):
    pass


def _file_reader(project: str, branch: str, token: str) -> Callable[[str], str | None]:
    def read(path: str) -> str | None:
        try:
            return raw_file(project, path, branch, token)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == httpx.codes.NOT_FOUND:
                return None
            raise _UnreadableError(type(exc).__name__) from exc
        except UNREADABLE_ERRORS as exc:
            raise _UnreadableError(type(exc).__name__) from exc

    return read


def read_repository(project: str, token: str) -> RepositoryAnswer:
    try:
        info = api_get(f"projects/{quote(project, safe='')}", token).json()
        ci_path, branch, project_id = info["ci_config_path"], str(info["default_branch"]), int(info["id"])
        closure = pipeline_files.default_branch_files(_file_reader(project, branch, token), project)
    except _UnreadableError as exc:
        return RepositoryAnswer(project, unreadable=f"the forge's answer could not be read ({exc})")
    except KeyError as exc:
        return RepositoryAnswer(project, unreadable=f"the forge's answer lacks {exc}")
    except UNREADABLE_ERRORS as exc:
        return RepositoryAnswer(project, unreadable=f"the forge's answer could not be read ({type(exc).__name__})")
    return RepositoryAnswer(project, project_id=project_id, ci_path=ci_path, closure=closure)


def _verdict(check: str, red: list[str], warn: list[str], ok: str) -> Row:
    if red:
        return Row(check, State.RED, "; ".join(red))
    if warn:
        return Row(check, State.WARN, "; ".join(warn))
    return Row(check, State.OK, ok)


def _unreadable(answers: list[RepositoryAnswer]) -> list[str]:
    return [f"{answer.project}: {answer.unreadable}" for answer in answers if answer.unreadable]


def readable_row(answers: list[RepositoryAnswer]) -> Row:
    red = [f"{a.project}: {a.closure.refusal}" for a in answers if a.closure and a.closure.refusal]
    return _verdict(READABLE_CHECK, red, _unreadable(answers), "the include closure of each main CI file can be read")


def covered_row(answers: list[RepositoryAnswer]) -> Row:
    red, warn = [], _unreadable(answers)
    for answer in answers:
        if answer.closure is None or declares_no_ci_files(answer.project):
            continue
        if answer.closure.refusal:
            warn.append(f"{answer.project}: the closure cannot be read, so it is not judged")
        elif outside := ci_files.outside_the_table(answer.project, answer.closure.files):
            red.append(f"{answer.project}: the CI files include {', '.join(outside)}, which the protected list omits")
    return _verdict(COVERED_CHECK, red, warn, "every file the CI files include is on the protected list")


def ci_path_row(answers: list[RepositoryAnswer]) -> Row:
    red = [
        f"{a.project}: {reason}"
        for a in answers
        if not a.unreadable and not declares_no_ci_files(a.project) and (reason := ci_files.ci_path_refusal(a.ci_path))
    ]
    return _verdict(CI_PATH_CHECK, red, _unreadable(answers), "each project reads its pipeline from the default path")


def project_ids_row(answers: list[RepositoryAnswer]) -> Row:
    red = [
        f"{a.project}: number {a.project_id} resolves to {found or 'nothing'}"
        for a in answers
        if not a.unreadable and (found := GitLabProject.objects.path_for(str(a.project_id))) != a.project
    ]
    return _verdict(PROJECT_IDS_CHECK, red, _unreadable(answers), "each ruled project number resolves to its path")


def writer_rules_rows(*, bot_token: str) -> list[Row]:
    answers = [read_repository(project, bot_token) for project in sorted(ruled_ci_files())]
    return [
        readable_row(answers),
        covered_row(answers),
        ci_path_row(answers),
        project_ids_row(answers),
    ]
