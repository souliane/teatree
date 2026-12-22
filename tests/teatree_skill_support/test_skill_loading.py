from pathlib import Path
from unittest.mock import patch

import pytest

import teatree.skill_support.index as skill_index_mod
import teatree.skill_support.loading as skill_loading_mod
from teatree.skill_support.loading import (
    INTERNALS_SKILL_NAME,
    SkillLoadingPolicy,
    SkillSelectionResult,
    _dedupe,
    _git_remote_urls,
    _matches_any_remote,
)

# ── SkillSelectionResult ────────────────────────────────────────────


def test_skill_selection_result_defaults():
    result = SkillSelectionResult(skills=["a"])
    assert result.lifecycle_skill == ""
    assert result.ask_user is False


# ── SkillLoadingPolicy.lifecycle_for_status ─────────────────────────


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("not_started", "ticket"),
        ("work_started", "code"),
        ("coded", "test"),
        ("tested", "review"),
        ("self_reviewed", "ship"),
        ("pr_opened", "debug"),
        ("unknown_status", ""),
    ],
)
def test_lifecycle_for_status(status, expected):
    assert SkillLoadingPolicy.lifecycle_for_status(status) == expected


# ── SkillLoadingPolicy.lifecycle_for_phase ──────────────────────────


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        ("ticket-intake", "ticket"),
        ("coding", "code"),
        ("testing", "test"),
        ("e2e", "e2e"),
        ("reviewing", "review"),
        ("shipping", "ship"),
        ("debugging", "debug"),
        ("requesting_review", "review-request"),
        ("retrospecting", "retro"),
        ("answering", "answerer"),
        ("bughunt", "debug"),
        ("critic_reviewing", "review"),
        ("directive_interpreting", "architecture-design"),
        ("e2e_reviewing", "e2e-review"),
        ("scanning_news", "scanning-news"),
        ("triage_assessing", "triaging-issues"),
        ("nonexistent", ""),
    ],
)
def test_lifecycle_for_phase(phase, expected):
    assert SkillLoadingPolicy.lifecycle_for_phase(phase) == expected


def test_runtime_sweep_uses_configured_skill_instead_of_declared_default(tmp_path: Path) -> None:
    selected = SkillLoadingPolicy().select_for_runtime_phase(
        cwd=tmp_path,
        phase="backlog_sweep",
        overlay_skill_metadata={},
        agent_declared_skills=["sweeping-tickets"],
        lifecycle_skill_override="custom-sweep",
    )

    assert selected.lifecycle_skill == "custom-sweep"
    assert "custom-sweep" in selected.skills
    assert "sweeping-tickets" not in selected.skills


# ── SkillLoadingPolicy.select_for_agent_launch ──────────────────────


def _launch(tmp_path, **overrides):
    policy = SkillLoadingPolicy()
    defaults = {
        "cwd": tmp_path,
        "overlay_skill_metadata": {},
        "ticket_status": "",
        "explicit_phase": "",
        "explicit_skills": [],
        "overlay_active": False,
    }
    defaults.update(overrides)
    return policy.select_for_agent_launch(**defaults)


def test_select_for_agent_launch_phase_and_skills_raises(tmp_path: Path):
    with pytest.raises(ValueError, match="--phase and --skill cannot be used together"):
        _launch(tmp_path, explicit_phase="coding", explicit_skills=["test"])


def test_select_for_agent_launch_unknown_phase_raises(tmp_path: Path):
    with pytest.raises(ValueError, match="Unknown phase: banana"):
        _launch(tmp_path, explicit_phase="banana")


def test_select_for_agent_launch_explicit_phase(tmp_path: Path):
    result = _launch(tmp_path, explicit_phase="coding")
    assert result.lifecycle_skill == "code"
    assert "code" in result.skills
    assert result.ask_user is False


def test_select_for_agent_launch_explicit_skills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(skill_index_mod, "DEFAULT_SKILLS_DIR", Path(__file__).resolve().parents[2] / "skills")
    result = _launch(tmp_path, explicit_skills=["test", "debug"])
    assert result.skills.index("workspace") < result.skills.index("test")
    assert result.skills.index("systematic-debugging") < result.skills.index("debug")
    assert result.lifecycle_skill == ""
    assert result.ask_user is False


def test_select_for_agent_launch_ticket_status(tmp_path: Path):
    result = _launch(tmp_path, ticket_status="coded")
    assert result.lifecycle_skill == "test"
    assert "test" in result.skills


def test_select_for_agent_launch_no_inputs_asks_user(tmp_path: Path):
    result = _launch(tmp_path)
    assert result.ask_user is True


def test_select_for_agent_launch_overlay_active(tmp_path: Path):
    result = _launch(
        tmp_path,
        overlay_skill_metadata={"skill_path": "t3:acme"},
        overlay_active=True,
        explicit_phase="debugging",
    )
    assert "t3:acme" in result.skills
    assert "debug" in result.skills


# ── SkillLoadingPolicy.select_for_session_start (cwd/overlay context) ──


def test_select_for_session_start_framework_from_cwd(tmp_path: Path):
    (tmp_path / "manage.py").touch()
    policy = SkillLoadingPolicy()
    result = policy.select_for_session_start(
        cwd=tmp_path,
        overlay_skill_metadata={},
        loaded_skills=set(),
    )
    assert "ac-django" in result.skills
    # No prompt intent means no lifecycle skill from the hook.
    assert result.lifecycle_skill == ""


def test_select_for_session_start_filters_loaded(tmp_path: Path):
    (tmp_path / "manage.py").touch()
    policy = SkillLoadingPolicy()
    result = policy.select_for_session_start(
        cwd=tmp_path,
        overlay_skill_metadata={},
        loaded_skills={"ac-django"},
    )
    assert "ac-django" not in result.skills


def test_select_for_session_start_no_context(tmp_path: Path):
    policy = SkillLoadingPolicy()
    result = policy.select_for_session_start(
        cwd=tmp_path,
        overlay_skill_metadata={},
        loaded_skills=set(),
    )
    assert result.skills == []
    assert result.lifecycle_skill == ""


# ── SkillLoadingPolicy.select_for_runtime_phase ────────────────────


def test_select_for_runtime_phase_known(tmp_path: Path):
    policy = SkillLoadingPolicy()
    result = policy.select_for_runtime_phase(
        cwd=tmp_path,
        phase="testing",
        overlay_skill_metadata={},
    )
    assert result.lifecycle_skill == "test"
    assert "test" in result.skills


def test_select_for_runtime_phase_dogfood_smoke_never_carries_the_attended_skill(tmp_path: Path):
    result = SkillLoadingPolicy().select_for_runtime_phase(
        cwd=tmp_path,
        phase="dogfood_smoke",
        overlay_skill_metadata={},
        skill_index=skill_index_mod.build_skill_index([Path(__file__).resolve().parents[2] / "skills"]),
    )
    assert result.lifecycle_skill == "dogfooding"
    assert "dogfooding" in result.skills
    assert "coordinating" in result.skills
    assert "interactive" not in result.skills


def test_select_for_runtime_phase_unknown(tmp_path: Path):
    policy = SkillLoadingPolicy()
    result = policy.select_for_runtime_phase(
        cwd=tmp_path,
        phase="unknown-phase",
        overlay_skill_metadata={},
    )
    assert result.lifecycle_skill == ""
    assert result.skills == []


def test_select_for_runtime_phase_with_overlay(tmp_path: Path):
    policy = SkillLoadingPolicy()
    result = policy.select_for_runtime_phase(
        cwd=tmp_path,
        phase="coding",
        overlay_skill_metadata={"skill_path": "t3:overlay"},
    )
    assert result.lifecycle_skill == "code"


# ── _overlay_in_scope (drives whether the overlay skill + companions load) ──


def test_overlay_in_scope_when_active(tmp_path: Path):
    assert (
        SkillLoadingPolicy._overlay_in_scope(
            cwd=tmp_path,
            overlay_skill_metadata={"skill_path": "t3:acme"},
            overlay_active=True,
        )
        is True
    )


def test_overlay_out_of_scope_when_cwd_has_no_remote(tmp_path: Path):
    # Real ``_matches_any_remote`` against a non-repo directory: no remote to
    # match, so an inactive overlay stays out of scope.
    assert (
        SkillLoadingPolicy._overlay_in_scope(
            cwd=tmp_path,
            overlay_skill_metadata={"skill_path": "t3:acme", "remote_patterns": ["*acme*"]},
            overlay_active=False,
        )
        is False
    )


def test_overlay_out_of_scope_when_remote_patterns_not_a_list(tmp_path: Path):
    assert (
        SkillLoadingPolicy._overlay_in_scope(
            cwd=tmp_path,
            overlay_skill_metadata={"skill_path": "t3:acme", "remote_patterns": "not-a-list"},
            overlay_active=False,
        )
        is False
    )


def test_overlay_out_of_scope_when_remote_patterns_empty(tmp_path: Path):
    assert (
        SkillLoadingPolicy._overlay_in_scope(
            cwd=tmp_path,
            overlay_skill_metadata={"skill_path": "t3:acme", "remote_patterns": []},
            overlay_active=False,
        )
        is False
    )


def test_overlay_out_of_scope_when_remote_patterns_all_non_string(tmp_path: Path):
    assert (
        SkillLoadingPolicy._overlay_in_scope(
            cwd=tmp_path,
            overlay_skill_metadata={"skill_path": "t3:acme", "remote_patterns": [123, None, ""]},
            overlay_active=False,
        )
        is False
    )


def test_overlay_in_scope_on_remote_match(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("teatree.skill_support.loading._matches_any_remote", lambda _cwd, _patterns: True)
    assert (
        SkillLoadingPolicy._overlay_in_scope(
            cwd=tmp_path,
            overlay_skill_metadata={"skill_path": "t3:acme", "remote_patterns": ["*acme*"]},
            overlay_active=False,
        )
        is True
    )


def test_overlay_out_of_scope_on_remote_no_match(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("teatree.skill_support.loading._matches_any_remote", lambda _cwd, _patterns: False)
    assert (
        SkillLoadingPolicy._overlay_in_scope(
            cwd=tmp_path,
            overlay_skill_metadata={"skill_path": "t3:acme", "remote_patterns": ["*acme*"]},
            overlay_active=False,
        )
        is False
    )


# ── the overlay skill_path guard in _base_detected_skills ───────────────────


def test_base_detected_skills_omits_overlay_skill_when_no_skill_path(tmp_path: Path):
    # In scope (active) but the overlay declares no skill_path -> nothing appended.
    ordered = SkillLoadingPolicy()._base_detected_skills(
        cwd=tmp_path,
        overlay_skill_metadata={},
        overlay_active=True,
    )
    assert ordered == []


def test_base_detected_skills_omits_overlay_skill_when_skill_path_blank(tmp_path: Path):
    ordered = SkillLoadingPolicy()._base_detected_skills(
        cwd=tmp_path,
        overlay_skill_metadata={"skill_path": "  "},
        overlay_active=True,
    )
    assert ordered == []


def test_base_detected_skills_includes_overlay_skill_when_active(tmp_path: Path):
    ordered = SkillLoadingPolicy()._base_detected_skills(
        cwd=tmp_path,
        overlay_skill_metadata={"skill_path": "t3:acme"},
        overlay_active=True,
    )
    assert ordered == ["t3:acme"]


def _overlay_skill_entries(tmp_path: Path, skill_path: str) -> list[str]:
    return SkillLoadingPolicy()._base_detected_skills(
        cwd=tmp_path,
        overlay_skill_metadata={"skill_path": skill_path},
        overlay_active=True,
    )


def test_a_directory_skill_path_is_dropped_with_a_warning(tmp_path: Path, caplog):
    skills_tree = tmp_path / "skills"
    skills_tree.mkdir()

    with caplog.at_level("WARNING", logger=skill_loading_mod.__name__):
        ordered = _overlay_skill_entries(tmp_path, str(skills_tree))

    assert ordered == []
    assert [
        r.getMessage()
        for r in caplog.records
        if str(skills_tree) in r.getMessage() and "is not a <skill>/SKILL.md file" in r.getMessage()
    ]


def test_an_existing_absolute_skill_md_is_kept(tmp_path: Path, caplog):
    skill_md = tmp_path / "skills" / "acme" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("# acme\n", encoding="utf-8")

    with caplog.at_level("WARNING", logger=skill_loading_mod.__name__):
        ordered = _overlay_skill_entries(tmp_path, str(skill_md))

    assert ordered == [str(skill_md)]
    assert not caplog.records


def test_a_missing_absolute_skill_md_is_dropped_with_a_warning(tmp_path: Path, caplog):
    ghost = tmp_path / "skills" / "gone" / "SKILL.md"

    with caplog.at_level("WARNING", logger=skill_loading_mod.__name__):
        ordered = _overlay_skill_entries(tmp_path, str(ghost))

    assert ordered == []
    assert [
        r.getMessage()
        for r in caplog.records
        if str(ghost) in r.getMessage() and "names a SKILL.md that does not exist" in r.getMessage()
    ]


def test_a_non_skill_md_file_is_dropped_with_a_warning(tmp_path: Path, caplog):
    readme = tmp_path / "README.md"
    readme.write_text("# readme\n", encoding="utf-8")

    with caplog.at_level("WARNING", logger=skill_loading_mod.__name__):
        ordered = _overlay_skill_entries(tmp_path, str(readme))

    assert ordered == []
    assert [
        r.getMessage()
        for r in caplog.records
        if str(readme) in r.getMessage() and "is not a <skill>/SKILL.md file" in r.getMessage()
    ]


@pytest.mark.parametrize("skill_path", ["skills/t3-acme/SKILL.md", "t3:acme", "t3-acme"])
def test_generator_relative_and_name_shaped_skill_paths_are_kept_silently(tmp_path: Path, caplog, skill_path):
    with caplog.at_level("WARNING", logger=skill_loading_mod.__name__):
        ordered = _overlay_skill_entries(tmp_path, skill_path)

    assert ordered == [skill_path]
    assert not caplog.records


def test_a_skill_md_path_whose_directory_is_on_disk_raises_no_missing_warning(caplog):
    index = [{"skill": "internals", "requires": []}]

    with caplog.at_level("WARNING", logger=skill_loading_mod.__name__):
        resolved = SkillLoadingPolicy._resolve_requires_chain(["/repo/skills/internals/SKILL.md"], index)

    assert resolved == ["/repo/skills/internals/SKILL.md"]
    assert not [r for r in caplog.records if "resolves to no SKILL.md" in r.getMessage()]


def test_a_skill_md_path_no_root_holds_still_warns(caplog):
    with caplog.at_level("WARNING", logger=skill_loading_mod.__name__):
        SkillLoadingPolicy._resolve_requires_chain(["/repo/skills/ghost/SKILL.md"], [])

    assert [r for r in caplog.records if "resolves to no SKILL.md" in r.getMessage()]


# ── overlay-companion skills are scoped to overlay work ─────────────


_OVERLAY_META = {"skill_path": "t3:acme", "remote_patterns": ["*acme-product*"]}
_COMPANIONS = ["t3-acme-review", "acme-conventions"]


def test_companion_skills_required_when_overlay_active(tmp_path: Path):
    # Overlay work in scope (overlay_active) → companion skills ARE required,
    # alongside the overlay's own skill.
    policy = SkillLoadingPolicy()
    result = policy.select_for_runtime_phase(
        cwd=tmp_path,
        phase="coding",
        overlay_skill_metadata=_OVERLAY_META,
        companion_skills=_COMPANIONS,
    )
    assert "t3:acme" in result.skills
    assert "t3-acme-review" in result.skills
    assert "acme-conventions" in result.skills


def test_companion_skills_required_when_remote_matches_overlay(tmp_path: Path, monkeypatch):
    # Overlay-repo agent launch (the cwd's remote matches the overlay's patterns,
    # with a lifecycle from ticket status) → the overlay skill AND its companion
    # skills are required even though the overlay is not session-active.
    monkeypatch.setattr(
        "teatree.skill_support.loading._matches_any_remote",
        lambda _cwd, _patterns: True,
    )
    policy = SkillLoadingPolicy()
    result = policy.select_for_agent_launch(
        cwd=tmp_path,
        overlay_skill_metadata=_OVERLAY_META,
        ticket_status="work_started",
        explicit_phase="",
        explicit_skills=[],
        overlay_active=False,
        companion_skills=_COMPANIONS,
    )
    assert "t3:acme" in result.skills
    assert "t3-acme-review" in result.skills
    assert "acme-conventions" in result.skills


def test_companion_skills_not_required_for_core_only_work(tmp_path: Path, monkeypatch):
    # Teatree-core-only work: overlay NOT active and the cwd's remote does NOT
    # match the overlay's patterns. The overlay companion skills must NOT be
    # required — they are scoped to overlay work, not core work.
    monkeypatch.setattr(
        "teatree.skill_support.loading._matches_any_remote",
        lambda _cwd, _patterns: False,
    )
    policy = SkillLoadingPolicy()
    result = policy.select_for_agent_launch(
        cwd=tmp_path,
        overlay_skill_metadata=_OVERLAY_META,
        ticket_status="work_started",
        explicit_phase="",
        explicit_skills=[],
        overlay_active=False,
        companion_skills=_COMPANIONS,
    )
    assert "t3:acme" not in result.skills
    assert "t3-acme-review" not in result.skills
    assert "acme-conventions" not in result.skills
    # The lifecycle skill is unaffected — core work still gets `code`.
    assert "code" in result.skills


def test_session_start_surfaces_overlay_skill_and_companions_on_remote_match(tmp_path: Path, monkeypatch):
    # The SessionStart path has no lifecycle skill and no session-active
    # overlay: the cwd's remote match is the ONLY overlay-scope signal it has.
    # A matching remote means overlay work, so the overlay's own skill and its
    # companions are surfaced as HARD demands.
    monkeypatch.setattr(
        "teatree.skill_support.loading._matches_any_remote",
        lambda _cwd, _patterns: True,
    )
    policy = SkillLoadingPolicy()
    result = policy.select_for_session_start(
        cwd=tmp_path,
        overlay_skill_metadata=_OVERLAY_META,
        loaded_skills=set(),
        companion_skills=_COMPANIONS,
    )
    assert "t3:acme" in result.skills
    assert "t3-acme-review" in result.skills
    assert "acme-conventions" in result.skills


def test_session_start_withholds_overlay_skill_when_remote_does_not_match(tmp_path: Path, monkeypatch):
    # ANTI-VACUITY TWIN: the single flipped input is the remote match. Core-only
    # work keeps the overlay skill and its companions out of the demand set.
    monkeypatch.setattr(
        "teatree.skill_support.loading._matches_any_remote",
        lambda _cwd, _patterns: False,
    )
    policy = SkillLoadingPolicy()
    result = policy.select_for_session_start(
        cwd=tmp_path,
        overlay_skill_metadata=_OVERLAY_META,
        loaded_skills=set(),
        companion_skills=_COMPANIONS,
    )
    assert "t3:acme" not in result.skills
    assert "t3-acme-review" not in result.skills
    assert "acme-conventions" not in result.skills


def test_framework_detection_independent_of_overlay_scope(tmp_path: Path, monkeypatch):
    # Framework skills are detected from the cwd, not gated on overlay scope:
    # a teatree-core dir with a Django manage.py still yields `ac-django` even
    # though the overlay companions are correctly withheld.
    (tmp_path / "manage.py").touch()
    monkeypatch.setattr(
        "teatree.skill_support.loading._matches_any_remote",
        lambda _cwd, _patterns: False,
    )
    policy = SkillLoadingPolicy()
    result = policy.select_for_agent_launch(
        cwd=tmp_path,
        overlay_skill_metadata=_OVERLAY_META,
        ticket_status="work_started",
        explicit_phase="",
        explicit_skills=[],
        overlay_active=False,
        companion_skills=_COMPANIONS,
    )
    assert "ac-django" in result.skills
    assert "t3-acme-review" not in result.skills
    assert "acme-conventions" not in result.skills


# ── detect_framework_skills ─────────────────────────────────────────


def test_detect_manage_py(tmp_path: Path):
    (tmp_path / "manage.py").touch()
    assert SkillLoadingPolicy.detect_framework_skills(tmp_path) == ["ac-django", "ac-python"]


def test_detect_django_in_pyproject(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["django>=4.2"]')
    assert SkillLoadingPolicy.detect_framework_skills(tmp_path) == ["ac-django", "ac-python"]


def test_detect_python_in_pyproject(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'mypkg'")
    assert SkillLoadingPolicy.detect_framework_skills(tmp_path) == ["ac-python"]


def test_detect_fastapi_in_pyproject(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["fastapi[standard]>=0.115"]')
    assert SkillLoadingPolicy.detect_framework_skills(tmp_path) == ["ac-python", "fastapi"]


def test_detect_fastapi_in_requirements_txt(tmp_path: Path):
    (tmp_path / "requirements.txt").write_text("fastapi==0.120.1\nfastapi-cli==0.0.14\n")
    assert SkillLoadingPolicy.detect_framework_skills(tmp_path) == ["ac-python", "fastapi"]


def test_detect_django_wins_over_fastapi_in_pyproject(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["django>=4.2", "fastapi>=0.115"]')
    assert SkillLoadingPolicy.detect_framework_skills(tmp_path) == ["ac-django", "ac-python"]


def test_detect_python_from_setup_py(tmp_path: Path):
    (tmp_path / "setup.py").touch()
    assert SkillLoadingPolicy.detect_framework_skills(tmp_path) == ["ac-python"]


def test_detect_python_from_requirements_txt(tmp_path: Path):
    (tmp_path / "requirements.txt").touch()
    assert SkillLoadingPolicy.detect_framework_skills(tmp_path) == ["ac-python"]


def test_detect_nothing(tmp_path: Path):
    assert SkillLoadingPolicy.detect_framework_skills(tmp_path) == []


def test_detect_pyproject_oserror(tmp_path: Path, monkeypatch):
    (tmp_path / "pyproject.toml").touch()
    monkeypatch.setattr(Path, "read_text", _raise_oserror)
    assert SkillLoadingPolicy.detect_framework_skills(tmp_path) == []


def test_detect_walks_parents(tmp_path: Path):
    subdir = tmp_path / "a" / "b" / "c"
    subdir.mkdir(parents=True)
    (tmp_path / "manage.py").touch()
    assert SkillLoadingPolicy.detect_framework_skills(subdir) == ["ac-django", "ac-python"]


# ── detect_internals_skill ──────────────────────────────────────────


def _make_teatree_checkout(root: Path) -> Path:
    package = root / "src" / "teatree"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    return root


def test_detect_internals_in_a_teatree_checkout(tmp_path: Path):
    assert SkillLoadingPolicy.detect_internals_skill(_make_teatree_checkout(tmp_path)) == [INTERNALS_SKILL_NAME]


def test_detect_internals_walks_parents(tmp_path: Path):
    subdir = _make_teatree_checkout(tmp_path) / "src" / "teatree" / "mcp"
    subdir.mkdir(parents=True)
    assert SkillLoadingPolicy.detect_internals_skill(subdir) == [INTERNALS_SKILL_NAME]


def test_detect_internals_skipped_outside_a_teatree_checkout(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["teatree>=1"]')
    assert SkillLoadingPolicy.detect_internals_skill(tmp_path) == []


def test_a_teatree_checkout_dispatch_carries_the_internals_skill(tmp_path: Path):
    result = _launch(_make_teatree_checkout(tmp_path), explicit_phase="coding")
    assert INTERNALS_SKILL_NAME in result.skills


def test_a_non_teatree_dispatch_does_not_carry_the_internals_skill(tmp_path: Path):
    (tmp_path / "manage.py").touch()
    result = _launch(tmp_path, explicit_phase="coding")
    assert INTERNALS_SKILL_NAME not in result.skills
    assert "ac-django" in result.skills


_OSERROR_MSG = "permission denied"


def _raise_oserror(*_args, **_kwargs):
    raise OSError(_OSERROR_MSG)


# ── _dedupe ────────────────────────────────────────────────────────


def test_dedupe_preserves_order():
    assert _dedupe(["a", "b", "a", "c", "b"]) == ["a", "b", "c"]


def test_dedupe_empty():
    assert _dedupe([]) == []


def test_dedupe_collapses_a_skill_md_path_onto_its_directory_name_keeping_namespaces():
    skills = ["/a/skills/internals/SKILL.md", "internals", "t3:code", "code"]

    assert _dedupe(skills) == ["/a/skills/internals/SKILL.md", "t3:code", "code"]


# ── _matches_any_remote ─────────────────────────────────────────────


def test_matches_any_remote_true(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "teatree.skill_support.loading._git_remote_urls",
        lambda _cwd: ["git@github.com:acme/repo.git"],
    )
    assert _matches_any_remote(tmp_path, ["*acme*"]) is True


def test_matches_any_remote_false(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "teatree.skill_support.loading._git_remote_urls",
        lambda _cwd: ["git@github.com:other/repo.git"],
    )
    assert _matches_any_remote(tmp_path, ["*acme*"]) is False


def test_matches_any_remote_no_urls(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "teatree.skill_support.loading._git_remote_urls",
        lambda _cwd: [],
    )
    assert _matches_any_remote(tmp_path, ["*acme*"]) is False


# ── _git_remote_urls ────────────────────────────────────────────────


def test_git_remote_urls_with_origin(tmp_path: Path) -> None:
    with patch.object(skill_loading_mod.git, "remote_url", return_value="git@github.com:acme/repo.git"):
        assert _git_remote_urls(tmp_path) == ["git@github.com:acme/repo.git"]


def test_git_remote_urls_fallback_to_remote_v(tmp_path: Path) -> None:
    with (
        patch.object(skill_loading_mod.git, "remote_url", return_value=""),
        patch.object(
            skill_loading_mod.git,
            "run",
            return_value=(
                "upstream\tgit@github.com:acme/repo.git (fetch)\nupstream\tgit@github.com:acme/repo.git (push)"
            ),
        ),
    ):
        result = _git_remote_urls(tmp_path)
    assert result == ["git@github.com:acme/repo.git"]


def test_git_remote_urls_fallback_multiple_remotes(tmp_path: Path) -> None:
    with (
        patch.object(skill_loading_mod.git, "remote_url", return_value=""),
        patch.object(
            skill_loading_mod.git,
            "run",
            return_value="fork\tgit@github.com:me/repo.git (fetch)\nupstream\tgit@github.com:acme/repo.git (fetch)",
        ),
    ):
        result = _git_remote_urls(tmp_path)
    assert result == ["git@github.com:me/repo.git", "git@github.com:acme/repo.git"]


def test_git_remote_urls_fallback_empty(tmp_path: Path) -> None:
    with (
        patch.object(skill_loading_mod.git, "remote_url", return_value=""),
        patch.object(skill_loading_mod.git, "run", return_value=""),
    ):
        assert _git_remote_urls(tmp_path) == []


# ── the requires closure resolves against every skill root ──


def _write_skill(root: Path, name: str, requires: list[str] | None = None) -> None:
    lines = ["---", f"name: {name}", *(["requires:", *(f"  - {dep}" for dep in requires)] if requires else []), "---"]
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / name / "SKILL.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_without_an_index_the_closure_reaches_a_skill_only_an_install_root_holds(tmp_path: Path, monkeypatch):
    local, installed = tmp_path / "repo-skills", Path.home() / ".agents" / "skills"
    _write_skill(local, "alpha", requires=["beta"])
    _write_skill(installed, "beta", requires=["gamma"])
    _write_skill(installed, "gamma")
    monkeypatch.setattr(skill_index_mod, "DEFAULT_SKILLS_DIR", local)

    result = SkillLoadingPolicy().select_for_agent_launch(
        cwd=tmp_path,
        overlay_skill_metadata={},
        ticket_status="",
        explicit_phase="",
        explicit_skills=["alpha"],
        overlay_active=False,
    )

    assert result.skills == ["gamma", "beta", "alpha"]


def test_a_required_skill_present_on_disk_raises_no_missing_warning(tmp_path: Path, monkeypatch, caplog):
    installed = Path.home() / ".agents" / "skills"
    _write_skill(installed, "beta")
    monkeypatch.setattr(skill_index_mod, "DEFAULT_SKILLS_DIR", tmp_path / "repo-skills")

    with caplog.at_level("WARNING", logger=skill_loading_mod.__name__):
        SkillLoadingPolicy._resolve_requires_chain(["beta"], [])

    assert not [r for r in caplog.records if "resolves to no SKILL.md" in r.getMessage()]


def test_a_required_skill_absent_from_every_root_warns(tmp_path: Path, monkeypatch, caplog):
    monkeypatch.setattr(skill_index_mod, "DEFAULT_SKILLS_DIR", tmp_path / "repo-skills")

    with caplog.at_level("WARNING", logger=skill_loading_mod.__name__):
        SkillLoadingPolicy._resolve_requires_chain(["ghost"], [{"skill": "ghost", "requires": []}])

    assert [r for r in caplog.records if "'ghost' resolves to no SKILL.md" in r.getMessage()]
