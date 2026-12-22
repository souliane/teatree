"""Tests for teatree.core.overlay_loader — TOML-based overlay discovery."""

import os
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

import teatree.config as config_mod
from teatree.config import TeaTreeConfig
from teatree.core.models import Ticket
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import (
    OverlayConfigResolver,
    first_offer,
    frontend_repos_for_overlay,
    get_all_overlays,
    get_overlay,
    get_overlay_for_repo,
    get_overlay_for_url,
    infer_overlay_for_url,
    resolve_overlay_name,
    ticket_repo_is_overlay_own,
)
from tests.teatree_core.gates._retired_core_registry import (
    CORE_OVERLAY,
    SUCCESSOR_ENTRY,
    SUCCESSOR_OVERLAY,
    seeded_overlay_registry,
    successor_registered_core_retired,
)
from tests.teatree_core.gates._two_overlay_registry import SiblingOverlay

owned_repos_for_overlay = OverlayConfigResolver.owned_repos

_GIT = shutil.which("git") or "git"


def _make_config(overlays: dict) -> TeaTreeConfig:
    """Build a TeaTreeConfig whose raw dict contains the given overlays section."""
    return TeaTreeConfig(raw={"overlays": overlays})


def _patch_landscape(overlays: dict, discovered: dict | None) -> ExitStack:
    """Patch the entry-point/TOML discovery landscape (the unstoppable external)."""
    stack = ExitStack()
    stack.enter_context(patch.object(config_mod, "load_config", return_value=_make_config(overlays)))
    stack.enter_context(patch("teatree.core.overlay_loader._discover_overlays", return_value=discovered or {}))
    return stack


class TestInferOverlayForUrl:
    """``infer_overlay_for_url`` maps a URL to the owning overlay."""

    def _overlay(self, repos: list[str]):
        class _Cfg:
            workspace_repos: ClassVar[list[str]] = []

        class _Overlay:
            config = _Cfg()

            def get_workspace_repos(self) -> list[str]:
                return repos

        return _Overlay()

    def test_empty_url_returns_empty(self):
        assert infer_overlay_for_url("") == ""

    def test_matches_via_get_workspace_repos(self):
        with patch(
            "teatree.core.overlay_loader.get_all_overlays",
            return_value={"gl": self._overlay(["acme/widgets"])},
        ):
            assert infer_overlay_for_url("https://gitlab.com/acme/widgets/-/issues/7") == "gl"

    def test_no_match_returns_empty(self):
        with patch(
            "teatree.core.overlay_loader.get_all_overlays",
            return_value={"gl": self._overlay(["other/repo"])},
        ):
            assert infer_overlay_for_url("https://gitlab.com/acme/widgets/-/issues/7") == ""

    def test_non_overlay_entry_is_skipped(self):
        class _Bare:
            config = None

        with patch(
            "teatree.core.overlay_loader.get_all_overlays",
            return_value={"bare": _Bare()},
        ):
            assert infer_overlay_for_url("https://example.com/x/issues/1") == ""

    def test_raising_overlay_does_not_block_others(self, caplog):
        class _Broken:
            def get_workspace_repos(self) -> list[str]:
                msg = "boom"
                raise RuntimeError(msg)

        with patch(
            "teatree.core.overlay_loader.get_all_overlays",
            return_value={"broken": _Broken(), "ok": self._overlay(["acme/widgets"])},
        ):
            assert infer_overlay_for_url("https://gitlab.com/acme/widgets/-/issues/7") == "ok"
        assert "failed during inference" in caplog.text

    def test_segment_boundary_prevents_prefix_collision(self):
        """``acme/widget`` must not own ``acme/widget-extra``.

        The slug ``acme/widget`` IS a raw substring of
        ``.../acme/widget-extra/issues/1``, so the old matcher wrongly
        claimed the URL. A segment-boundary match rejects it: the trailing
        path segment ``widget`` does not equal ``widget-extra``.
        """
        url = "https://github.com/acme/widget-extra/issues/1"
        with patch(
            "teatree.core.overlay_loader.get_all_overlays",
            return_value={"a": self._overlay(["acme/widget"])},
        ):
            assert infer_overlay_for_url(url) == ""

    def test_gitlab_subgroup_slug_resolves(self):
        """A GitLab subgroup ``owner/name`` slug still resolves its URL.

        The boundary-aware match must not regress GitLab subgroup paths
        (``group/subgroup/repo``) — the full project path parses correctly
        and the equal slug wins.
        """
        url = "https://gitlab.com/group/subgroup/repo/-/issues/3"
        with patch(
            "teatree.core.overlay_loader.get_all_overlays",
            return_value={"gl": self._overlay(["group/subgroup/repo"])},
        ):
            assert infer_overlay_for_url(url) == "gl"


def _init_repo_with_origin(path: Path, origin_url: str) -> None:
    """Create a real git repo at ``path`` with ``origin`` set to ``origin_url``."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run([_GIT, "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run([_GIT, "remote", "add", "origin", origin_url], cwd=path, check=True)


class _RepoOverlay(OverlayBase):
    """Concrete overlay exposing a fixed workspace-repo slug list."""

    def __init__(self, repos: list[str]) -> None:
        self._repos = repos

    def get_repos(self) -> list[str]:
        return self._repos

    def get_provision_steps(self, worktree):
        return []


class TestGetOverlayForRepo:
    """``get_overlay_for_repo`` maps the cwd git repo to its owning overlay.

    Resolves the overlay deterministically by the ``origin`` remote slug of
    the repo at the given path, matched against each registered overlay's
    ``get_workspace_repos()``. Returns ``None`` when the slug matches zero or
    more than one overlay so the caller can fall back without crashing.
    """

    def test_matches_repo_to_its_owning_overlay(self, tmp_path):
        repo = tmp_path / "widgets"
        _init_repo_with_origin(repo, "git@github.com:acme/widgets.git")
        overlays = {
            "a": _RepoOverlay(["acme/widgets"]),
            "b": _RepoOverlay(["other/repo"]),
        }
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
            resolved = get_overlay_for_repo(str(repo))
        assert resolved is overlays["a"]

    def test_no_match_returns_none(self, tmp_path):
        repo = tmp_path / "ghost"
        _init_repo_with_origin(repo, "git@github.com:acme/ghost.git")
        overlays = {
            "a": _RepoOverlay(["acme/widgets"]),
            "b": _RepoOverlay(["other/repo"]),
        }
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
            assert get_overlay_for_repo(str(repo)) is None

    def test_repo_without_origin_returns_none(self, tmp_path):
        repo = tmp_path / "no-origin"
        repo.mkdir()
        subprocess.run([_GIT, "init", "-q", "-b", "main"], cwd=repo, check=True)
        overlays = {"a": _RepoOverlay(["acme/widgets"])}
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
            assert get_overlay_for_repo(str(repo)) is None

    def test_non_overlay_entry_is_skipped(self, tmp_path):
        repo = tmp_path / "widgets"
        _init_repo_with_origin(repo, "git@github.com:acme/widgets.git")

        class _Bare:
            config = None

        overlays = {"bare": _Bare(), "a": _RepoOverlay(["acme/widgets"])}
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
            assert get_overlay_for_repo(str(repo)) is overlays["a"]

    def test_raising_overlay_does_not_block_others(self, tmp_path, caplog):
        repo = tmp_path / "widgets"
        _init_repo_with_origin(repo, "git@github.com:acme/widgets.git")

        class _Broken(OverlayBase):
            def get_repos(self) -> list[str]:
                msg = "boom"
                raise RuntimeError(msg)

            def get_workspace_repos(self) -> list[str]:
                msg = "boom"
                raise RuntimeError(msg)

            def get_provision_steps(self, worktree):
                return []

        overlays = {"broken": _Broken(), "a": _RepoOverlay(["acme/widgets"])}
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
            assert get_overlay_for_repo(str(repo)) is overlays["a"]
        assert "failed during repo resolution" in caplog.text


class TestTicketRepoIsOverlayOwn:
    """``ticket_repo_is_overlay_own`` scopes a ticket to its overlay's OWN repos.

    Distinguishes an overlay's canonical ``get_repos()`` from its broader
    ``get_workspace_repos()`` routing set — a ticket reached only through the
    latter (a sibling project's own repo-ownership config doesn't enumerate
    its own meta/tooling repo, so its tickets are routed through this
    overlay's workspace-repo list purely for dispatch) is not "this
    overlay's own codebase".
    """

    def _ticket(self, issue_url: str, overlay: str = "a") -> Ticket:
        return Ticket(issue_url=issue_url, overlay=overlay)

    def test_full_slug_match_against_own_repos_is_true(self):
        overlays = {"a": _RepoOverlay(["acme/widgets"])}
        ticket = self._ticket("https://github.com/acme/widgets/issues/7")
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=overlays):
            assert ticket_repo_is_overlay_own(ticket) is True

    def test_bare_name_match_against_own_repos_is_true(self):
        """Mirrors the bundled overlay's own ``get_repos() == ["teatree"]`` bare-name case."""
        overlays = {"a": _RepoOverlay(["teatree"])}
        ticket = self._ticket("https://github.com/souliane/teatree/issues/7")
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=overlays):
            assert ticket_repo_is_overlay_own(ticket) is True

    def test_routed_through_workspace_repo_not_in_get_repos_is_false(self):
        """A ticket owned only by ``get_workspace_repos()`` routing is NOT the overlay's own repo."""

        class _RoutedOverlay(_RepoOverlay):
            def get_workspace_repos(self) -> list[str]:
                return [*self._repos, "acme/sibling-tooling"]

        overlays = {"a": _RoutedOverlay(["acme/widgets"])}
        ticket = self._ticket("https://github.com/acme/sibling-tooling/issues/3")
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=overlays):
            assert ticket_repo_is_overlay_own(ticket) is False

    def test_blank_issue_url_fails_open(self):
        ticket = self._ticket("")
        assert ticket_repo_is_overlay_own(ticket) is True

    def test_unresolvable_overlay_fails_open(self):
        ticket = self._ticket("https://github.com/acme/widgets/issues/7", overlay="ghost-overlay")
        with patch("teatree.core.overlay_loader._discover_overlays", return_value={}):
            assert ticket_repo_is_overlay_own(ticket) is True

    def test_get_repos_raising_fails_open_and_does_not_propagate(self, caplog):
        class _Broken(_RepoOverlay):
            def get_repos(self) -> list[str]:
                msg = "boom"
                raise RuntimeError(msg)

        overlays = {"a": _Broken(["acme/widgets"])}
        ticket = self._ticket("https://github.com/acme/widgets/issues/7")
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=overlays):
            assert ticket_repo_is_overlay_own(ticket) is True
        assert "get_repos" in caplog.text


class TestGetOverlayForUrl:
    """``get_overlay_for_url`` resolves the owning overlay from a forge URL (TODO-282).

    The URL-context counterpart of ``get_overlay_for_ticket`` — for loop-tick
    call sites that hold a forge URL but no ticket/worktree row. With two
    overlays registered and no ``T3_OVERLAY_NAME``, a bare ``get_overlay()``
    raises ``Multiple overlays found``; resolving from the URL's repo-ownership
    match is unambiguous when exactly one overlay owns it, and fails loud
    naming the installed overlays when it cannot be resolved.
    """

    def _overlay(self, repos: list[str]) -> _RepoOverlay:
        return _RepoOverlay(repos)

    def _two_overlays_no_pin(self, overlays: dict):
        """Register the given overlays with ``T3_OVERLAY_NAME`` unset.

        Drives the real ``get_overlay()`` ambiguity path — the conftest pins
        ``T3_OVERLAY_NAME=t3-teatree`` globally, which would short-circuit the
        multi-overlay resolution under test.
        """
        env_without_pin = {k: v for k, v in os.environ.items() if k != "T3_OVERLAY_NAME"}
        return (
            patch.dict(os.environ, env_without_pin, clear=True),
            patch("teatree.core.overlay_loader._discover_overlays", return_value=overlays),
        )

    def test_single_overlay_resolves_without_url_match(self):
        overlays = {"only": self._overlay(["other/repo"])}
        env_patch, discover_patch = self._two_overlays_no_pin(overlays)
        with env_patch, discover_patch:
            resolved = get_overlay_for_url("https://github.com/acme/widgets/pull/7")
        assert resolved is overlays["only"]

    def test_empty_url_falls_back_to_ambient_default(self):
        overlays = {"only": self._overlay(["other/repo"])}
        env_patch, discover_patch = self._two_overlays_no_pin(overlays)
        with env_patch, discover_patch:
            assert get_overlay_for_url("") is overlays["only"]


class TestResolveOverlayName:
    """``resolve_overlay_name`` accepts only registered canonical names."""

    def test_registered_name_resolves_to_itself(self):
        with patch(
            "teatree.core.overlay_loader.OverlayConfigResolver.all_names",
            return_value=["t3-teatree", "t3-beta"],
        ):
            assert resolve_overlay_name("t3-teatree") == "t3-teatree"

    def test_short_aliases_do_not_resolve_to_entry_points(self):
        with patch(
            "teatree.core.overlay_loader.OverlayConfigResolver.all_names",
            return_value=["t3-teatree", "t3-beta"],
        ):
            assert resolve_overlay_name("teatree") is None
            assert resolve_overlay_name("beta") is None

    def test_unknown_name_resolves_to_none(self):
        with patch(
            "teatree.core.overlay_loader.OverlayConfigResolver.all_names",
            return_value=["t3-teatree", "t3-beta"],
        ):
            assert resolve_overlay_name("removed-overlay") is None
            assert resolve_overlay_name("synthetic-tag") is None
            assert resolve_overlay_name("a-multi-segment-stale-name") is None

    def test_empty_name_resolves_to_none(self):
        assert resolve_overlay_name("") is None

    def test_dispatchable_check_via_resolution(self):
        with patch(
            "teatree.core.overlay_loader.OverlayConfigResolver.all_names",
            return_value=["t3-teatree", "t3-beta"],
        ):
            assert resolve_overlay_name("t3-teatree") is not None
            assert resolve_overlay_name("removed-overlay") is None


class TestFrontendReposForOverlay:
    """``frontend_repos_for_overlay`` answers from the overlay config; an unknown overlay raises (fail-closed)."""

    def test_instantiable_overlay_answers_from_its_config(self):
        overlay = _StubOverlay()
        overlay.config.frontend_repos = ["from-config"]
        with _patch_landscape({}, discovered={"t3-stub": overlay}):
            assert frontend_repos_for_overlay("t3-stub") == ["from-config"]

    def test_genuinely_unknown_overlay_raises_for_fail_closed(self):
        with _patch_landscape({}, discovered={}), pytest.raises(ImproperlyConfigured):
            frontend_repos_for_overlay("removed-or-typo")


class TestOwnedReposForOverlay:
    """``owned_repos_for_overlay`` answers from ``config.owned_repos``; an unknown overlay raises (fail-closed)."""

    def test_instantiable_overlay_answers_from_its_config(self):
        overlay = _StubOverlay()
        overlay.config.owned_repos = {"github.com": ["souliane"]}
        with _patch_landscape({}, discovered={"t3-stub": overlay}):
            assert owned_repos_for_overlay("t3-stub") == {"github.com": ["souliane"]}

    def test_genuinely_unknown_overlay_raises_for_fail_closed(self):
        with _patch_landscape({}, discovered={}), pytest.raises(ImproperlyConfigured):
            owned_repos_for_overlay("removed-or-typo")


class TestDiscoverOverlaysBootstrapsDjango:
    """``_discover_overlays`` boots Django before eagerly importing overlay modules.

    An entry-point overlay module (``tests/_core_test_overlay.py``) does a
    module-level ``from teatree.core.models import Worktree`` — a Django model class,
    which needs the app registry populated. When the calling process's env already
    carries ``DJANGO_SETTINGS_MODULE=teatree.settings`` but ``django.setup()`` has not
    run, settings resolve fine (so the ``ImproperlyConfigured`` guard in
    ``overlay_skill_metadata`` never fires) yet the model import raises
    ``AppRegistryNotReady`` — crashing the very first bare ``t3`` command of a session.

    Driven in a child interpreter with the env var pre-set and ``django.setup()``
    unrun, mirroring an agent-session host that inherits the var from upstream of the
    shell. Pre-fix the child exits non-zero with ``AppRegistryNotReady``; post-fix
    ``_discover_overlays`` calls ``ensure_django`` first and resolves cleanly.
    """

    def _env_with_settings_preset(self) -> dict[str, str]:
        env = os.environ.copy()
        env["DJANGO_SETTINGS_MODULE"] = "teatree.settings"
        return env

    def test_discover_overlays_with_preset_settings_module_does_not_crash(self) -> None:
        probe = (
            "from teatree.core.overlay_loader import _discover_overlays\n"
            "overlays = _discover_overlays()\n"
            "print('discover-ok', sorted(overlays))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe],
            check=False,
            capture_output=True,
            text=True,
            env=self._env_with_settings_preset(),
        )
        assert result.returncode == 0, f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
        assert "AppRegistryNotReady" not in result.stderr
        assert "discover-ok" in result.stdout


# ── Test helpers ─────────────────────────────────────────────────────


@pytest.mark.usefixtures("control_store")
class TestRetiredCoreOverlay:
    def test_a_nameless_lookup_returns_the_remaining_overlay_once_core_is_retired(self):
        with successor_registered_core_retired():
            assert isinstance(get_overlay(), SiblingOverlay)
            assert set(get_all_overlays()) == {SUCCESSOR_OVERLAY}

    def test_a_retired_core_with_a_stale_definition_is_not_a_known_name(self):
        stale = {"retired": True, "path": "~/old", "class": "tests._core_test_overlay:TeatreeOverlay"}
        with seeded_overlay_registry({SUCCESSOR_OVERLAY: SUCCESSOR_ENTRY, CORE_OVERLAY: stale}):
            assert OverlayConfigResolver.all_names() == [SUCCESSOR_OVERLAY]
            assert resolve_overlay_name(CORE_OVERLAY) is None

    def test_a_pinned_retired_core_still_fails_loud(self):
        with (
            successor_registered_core_retired(),
            patch.dict(os.environ, {"T3_OVERLAY_NAME": CORE_OVERLAY}),
            pytest.raises(ImproperlyConfigured, match="not found"),
        ):
            get_overlay()


class _StubOverlay(OverlayBase):
    """Minimal concrete OverlayBase for testing."""

    def get_repos(self) -> list[str]:
        return []

    def get_provision_steps(self, worktree):
        return []


class TestFirstOffer:
    """A hook only one overlay has is asked of every installed overlay, in the order they are registered."""

    @staticmethod
    def _asked(*offers: object) -> object:
        overlays = {str(number): SimpleNamespace(hook=offer) for number, offer in enumerate(offers)}
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
            return first_offer(lambda overlay: overlay.hook)

    def test_the_first_overlay_that_has_it_answers(self) -> None:
        assert self._asked(None, "second", "third") == "second"

    def test_none_answers_where_no_overlay_has_it(self) -> None:
        assert self._asked(None, None) is None
        assert self._asked() is None

    def test_a_registry_that_cannot_be_read_is_never_an_overlay_without_the_hook(self) -> None:
        with (
            patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken")),
            pytest.raises(ImproperlyConfigured),
        ):
            first_offer(lambda overlay: overlay.hook)

    def test_an_instance_without_any_overlay_says_so_when_one_is_asked_for(self) -> None:
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value={}),
            patch("teatree.core.overlay_loader.pinned_overlay_name", return_value=""),
            pytest.raises(ImproperlyConfigured, match="No overlay is installed"),
        ):
            get_overlay()
