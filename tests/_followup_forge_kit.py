from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from fnmatch import fnmatch
from unittest.mock import MagicMock, patch

import httpx
import pytest

from teatree.backends.types import Service
from teatree.config import UserSettings
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import ROLLUP_QUERY_FAILED, CodeHostBackend
from teatree.core.overlay_loader import get_overlay
from teatree.core.review.review_route import ReviewChannel
from teatree.forge_writer.slack_log import LOG_CHANNEL_SETTING
from teatree.seam_default import overlay_settings, repos
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import REVIEWED_BY_FACTORY, DeclaredRepos, RepoOwner, RepoSpec, TrackerSpec
from teatree.types import RawAPIDict
from teatree.visual_qa import matches_triggers
from tests._declared_repos import channels_of, current_row, declare, entry, mark_actions, spec_entry, tracker_entry
from tests._factory_label_forge_kit import BILLINGAPI, FACTORY
from tests._send_gate import allow_forge_repos

type Project = list[RawAPIDict] | int | Exception

OWNER = "alice"
TOKEN_HOLDER = "factory-bot"
NOT_FOUND = 404
FORBIDDEN = 403

SKILLS = "example-group/skills"
CHARTS = "example-group/charts"
CLIENT = "example-group/example-client"
TRACKER = "example-group/tracker"

REVIEW_CHANNEL = ReviewChannel("review-channel", "C0REVIEW")
OPS_REVIEW_CHANNEL = ReviewChannel("ops-reviews", "C0OPSREVIEW")
SERVICE_REVIEW_CHANNEL = ReviewChannel("service-reviews", "C0SERVICEREVIEW")
WRITE_LOG_CHANNEL_ID = "C0WRITELOG"
#: The box the suite runs as, which also owns the merge requests and issues no `factory::<name>` label marks.
BOX = "vm-box"
SITE_SETTINGS = "site-settings"


_ROW = RepoSpec("", "main", "", RepoOwner.ENGINEERING, REVIEW_CHANNEL, enforces_mr_metadata=False)


def _repo(name: str, project_path: str, **declared: object) -> RepoSpec:
    return _ROW._replace(name=name, project_path=project_path, **declared)


#: The instance the scene stands for: a shop, the factory's two own repos and what another team owns.
SCENE_REPO_SPECS = (
    _repo("example-product", "example-group/example-product", default_branch="master", enforces_mr_metadata=True),
    _repo(
        "example-client",
        CLIENT,
        default_branch="master",
        enforces_mr_metadata=True,
        ci_test_jobs=("unit*", "lint*", "build:*"),
    ),
    _repo(
        "example-translations", "example-group/example-translations", default_branch="master", enforces_mr_metadata=True
    ),
    _repo("mailer", "example-group/mailer", default_branch="master", enforces_mr_metadata=True),
    _repo("svc-stock", "example-group/svc-stock", enforces_mr_metadata=True),
    _repo("skills", SKILLS),
    _repo("billingapi", BILLINGAPI, review=REVIEWED_BY_FACTORY),
    _repo("example-factory", FACTORY, review=REVIEWED_BY_FACTORY),
    _repo(SITE_SETTINGS, f"example-group/{SITE_SETTINGS}"),
    _repo("infra", "example-group/infra", owner=RepoOwner.DEVOPS, review=OPS_REVIEW_CHANNEL),
    _repo("charts", CHARTS, owner=RepoOwner.DEVOPS, review=OPS_REVIEW_CHANNEL),
    _repo("svc-tools", "example-group/svc-tools", review=SERVICE_REVIEW_CHANNEL),
)
SCENE_TRACKERS = (TrackerSpec("tracker", TRACKER, (("ui", "example-client"), ("api", "example-product"))),)
#: The repositories the owner-merge loop merges in, and the one it leaves to its merge train.
SCENE_OWNER_MERGE = frozenset(
    {
        "example-client",
        "example-translations",
        "mailer",
        "svc-stock",
        SITE_SETTINGS,
    }
)
SCENE_MERGE_TRAIN = frozenset({"example-product"})


def _scene_entry(spec: RepoSpec) -> dict[str, object]:
    previous = current_row().get("repositories", {})
    actions = (
        next(
            (fields.get("actions") for fields in previous.values() if fields.get("project_path") == spec.project_path),
            None,
        )
        if isinstance(previous, dict)
        else None
    )
    permissions = {"actions": actions} if actions is not None else {}
    return spec_entry(
        spec,
        owner_merge=spec.name in SCENE_OWNER_MERGE,
        merge_train=spec.name in SCENE_MERGE_TRAIN,
        mandatory_e2e=spec.project_path == CLIENT,
        **permissions,
    )


@pytest.fixture
def factory_scene(monkeypatch: pytest.MonkeyPatch) -> DeclaredRepos:
    """The one opt-in scene: what an instance declares, which the built-in default leaves empty."""
    declare(
        monkeypatch,
        [
            *(_scene_entry(spec) for spec in SCENE_REPO_SPECS),
            entry("tracker", TRACKER, actions=["read", "comment", "write_issue"]),
        ],
        trackers=[tracker_entry(tracker) for tracker in SCENE_TRACKERS],
        factory_repo="example-factory",
        review_channels=channels_of(SCENE_REPO_SPECS, REVIEW_CHANNEL),
        engineering_review_channel=REVIEW_CHANNEL.name,
    )
    declare_bot_authored(monkeypatch, frozenset({FACTORY, BILLINGAPI}))
    mark_actions(monkeypatch, {FACTORY}, add=("review_unasked",))
    declare_write_log_channel(monkeypatch)
    for setting, value in (
        ("REQUIRED_THIRD_PARTY_SERVICES", frozenset(Service)),
        ("FACTORY_UNMARKED_OWNER", BOX),
    ):
        declare_setting(monkeypatch, setting, value)
    return repos.declared_repos()


@pytest.fixture
def smoke_filing_allowed(factory_scene: DeclaredRepos, db: None) -> None:
    """The send proxy may deliver to the repo the smoke files in, as an instance's allowlist lets it."""
    allow_forge_repos(factory_scene.factory_project)


def declare_setting(monkeypatch: pytest.MonkeyPatch, setting: str, value: object) -> None:
    """An instance's overlay setting, on the settings module a config copies when built and on the config in force.

    The core test overlay's config declares none of the instance's settings, so its readers fall back to the module.
    """
    in_force = get_overlay(FACTORY_OVERLAY).config
    monkeypatch.setattr(overlay_settings, setting, value)
    if setting.lower() in type(in_force).model_fields:
        monkeypatch.setattr(in_force, setting.lower(), value)


def declare_write_log_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """The channel every forge write and access request is announced in, read by the worker and the writer alike."""
    monkeypatch.setenv(LOG_CHANNEL_SETTING, WRITE_LOG_CHANNEL_ID)


@pytest.fixture
def write_log_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    declare_write_log_channel(monkeypatch)


@pytest.fixture
def owned_example_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """The forge scope an instance declares: its own group on its forge."""
    declare_setting(monkeypatch, "OWNED_REPOS", {"gitlab.com": ["example-group"]})


#: The scene client's e2e suite: every file of it but its prose needs a run, and a changed spec is one to cover.
E2E_SUITE_GLOBS = ("e2e/*", "*/e2e/*")
E2E_SPEC_GLOBS = tuple(f"{suite}.spec.ts" for suite in E2E_SUITE_GLOBS)
#: Outside the suite, what no customer sees: prose, the CI definition and unit specs; any other path is displayed.
NOT_DISPLAYED_GLOBS = ("*.md", ".gitlab-ci.yml", "*/.gitlab-ci.yml", "*.spec.ts")
#: The scene client's runtime frontend source: its templates, styles and code.
FRONTEND_SOURCE_GLOBS = ("*.html", "*.scss", "*.css", "*.ts")


def _displayed(path: str) -> bool:
    if any(fnmatch(path, glob) for glob in E2E_SUITE_GLOBS):
        return not path.endswith(".md")
    return not any(fnmatch(path, glob) for glob in NOT_DISPLAYED_GLOBS)


def _scene_display_impact(changed_files: list[str]) -> bool:
    return any(_displayed(path) for path in changed_files)


def _scene_runtime_frontend(changed_files: list[str]) -> bool:
    """A displayed frontend source file outside the e2e suite."""
    return any(
        _displayed(path)
        and not any(fnmatch(path, glob) for glob in E2E_SUITE_GLOBS)
        and any(fnmatch(path, glob) for glob in FRONTEND_SOURCE_GLOBS)
        for path in changed_files
    )


def _scene_specs_to_run(changed_files: list[str]) -> tuple[str, ...]:
    return tuple(sorted(set(matches_triggers(changed_files, E2E_SPEC_GLOBS))))


@pytest.fixture
def e2e_scene(factory_scene: DeclaredRepos, monkeypatch: pytest.MonkeyPatch) -> DeclaredRepos:
    """The scene's client repo with its e2e suite: what is displayed, what is runtime frontend code, and which changed specs a run must cover.

    Patched on the class that answers for the built-in overlay, so a reset of the overlay cache keeps it.
    """
    declare_setting(monkeypatch, "FRONTEND_REPOS", ["example-client"])
    answering = type(get_overlay(FACTORY_OVERLAY))
    monkeypatch.setattr(answering, "classify_customer_display_impact", staticmethod(_scene_display_impact))
    monkeypatch.setattr(answering, "e2e_specs_to_run", staticmethod(_scene_specs_to_run))
    monkeypatch.setattr(answering, "changes_runtime_frontend", staticmethod(_scene_runtime_frontend))
    return factory_scene


def declare_bot_authored(monkeypatch: pytest.MonkeyPatch, slugs: frozenset[str]) -> None:
    mark_actions(monkeypatch, slugs, add=("write_as_bot", "sweep_issues"))


def overlay_following(*repos: str) -> MagicMock:
    overlay = MagicMock()
    overlay.get_followup_repos.return_value = list(repos)
    overlay.config.get_gitlab_token.return_value = "glpat-test"
    return overlay


def backend_over(overlay: object) -> OverlayBackends:
    return OverlayBackends(
        name=FACTORY_OVERLAY,
        hosts=(MagicMock(spec=CodeHostBackend),),
        messaging=None,
        ready_labels=(),
        identities=(OWNER,),
        overlay=overlay,
    )


def head_sha(iid: int) -> str:
    return f"{iid:040x}"


def merge_request(iid: int, *, author: str, draft: bool = False) -> RawAPIDict:
    return {
        "iid": iid,
        "sha": head_sha(iid),
        "draft": draft,
        "web_url": f"https://gitlab.com/group/project/-/merge_requests/{iid}",
        "title": f"fix: change {iid}",
        "author": {"username": author},
        "labels": [],
        "source_project_id": 1,
        "target_project_id": 1,
    }


@dataclass(slots=True)
class FakeForge:
    """The GitLab reads the followup scanners make: a project is its open MRs, or the HTTP status it answers."""

    projects: dict[str, Project] = field(default_factory=dict)
    changed_paths: dict[int, list[str]] = field(default_factory=dict)
    pipelines: dict[int, str | Exception] = field(default_factory=dict)
    project_lookups: list[str] = field(default_factory=list)

    def get_repo(self, *, repo: str) -> RawAPIDict:
        self.project_lookups.append(repo)
        answer = self.projects.get(repo, NOT_FOUND)
        if isinstance(answer, Exception):
            raise answer
        if answer == NOT_FOUND:
            return {"error": f"Could not resolve project: {repo}"}
        if isinstance(answer, int):
            request = httpx.Request("GET", "https://gitlab.com")
            response = httpx.Response(answer, request=request)
            msg = f"HTTP {answer}"
            raise httpx.HTTPStatusError(msg, request=request, response=response)
        return {"id": 1}

    def list_prs(self, *, repo: str, state: str = "", author: str = "") -> list[RawAPIDict]:
        del state, author
        answer = self.projects[repo]
        assert isinstance(answer, list)
        return list(answer)

    def current_user(self) -> str:
        return TOKEN_HOLDER

    def get_pr_diff(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        del repo
        return [{"new_path": path} for path in self.changed_paths.get(pr_iid, ["src/app.py"])]

    def fetch_pr_changed_paths(self, *, slug: str, pr_id: int) -> list[str]:
        del slug
        return self.changed_paths.get(pr_id, [])

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        del slug
        return head_sha(pr_id)

    def fetch_required_checks_rollup(self, *, slug: str, pr_id: int) -> list[RawAPIDict]:
        del slug
        status = self.pipelines.get(pr_id, "success")
        if isinstance(status, Exception):
            return [ROLLUP_QUERY_FAILED]
        return [{"sha": head_sha(pr_id), "status": status, "ref": "feature", "source": "push"}]


@contextmanager
def serving(forge: FakeForge) -> Iterator[None]:
    """Every GitLab host the loop builds is *forge*."""
    provider = MagicMock()
    provider.build_gitlab_host.return_value = forge
    with (
        patch("teatree.loop.scanners.pr_sweep_gitlab.get_backend_provider", return_value=provider),
        patch("teatree.loop.scanners.self_pr_gitlab.get_backend_provider", return_value=provider),
        patch("teatree.core.merge.ci_rollup.get_backend_provider", return_value=provider),
        patch(
            "teatree.approvals.self_review_author.get_effective_settings",
            return_value=UserSettings(user_identity_aliases=[OWNER]),
        ),
    ):
        yield
