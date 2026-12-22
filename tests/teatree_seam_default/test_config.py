"""The built-in config answers what an instance declares, read when asked; it declares nothing itself."""

from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from teatree.core.models import ConfigSetting
from teatree.core.review.mr_metadata import auto_created_description
from teatree.core.review.review_request_text import render_review_request
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay
from teatree.started_tickets.factory_branch import factory_branch_name
from tests._declared_repos import declare, entry
from tests._followup_forge_kit import REVIEW_CHANNEL
from tests._review_group import REVIEW_REQUEST_MENTION

ISSUE = "https://forge.example/acme/widgets/-/issues/970"
CARD_TITLE = "Cart page shows the wrong total"


def _shaping_overlay() -> DefaultOverlay:
    overlay = DefaultOverlay()
    overlay.config.mr_title_template = "{type}: {description} ({issue_url})"
    overlay.config.mr_title_types = {"fix": "fix", "feat": "feat", "chore": "chore"}
    return overlay


def test_the_declared_skill_root_holds_the_shipped_skills() -> None:
    skill_root = Path(str(DefaultOverlay().get_skill_metadata()["skill_root"]))

    assert (skill_root / "rules" / "SKILL.md").is_file()


def test_no_channel_is_scanned_for_review_broadcasts_while_none_is_declared() -> None:
    assert DefaultOverlayConfig().get_review_broadcast_channels() == []


@pytest.mark.usefixtures("factory_scene")
def test_the_declared_engineering_review_channel_is_the_one_scanned_for_review_broadcasts() -> None:
    assert DefaultOverlayConfig().get_review_broadcast_channels() == [REVIEW_CHANNEL]


def test_the_instance_entry_supplies_the_review_request_mention() -> None:
    registry = SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: {"review_request_mention": REVIEW_REQUEST_MENTION}}})
    overlay = DefaultOverlay()
    with patch("teatree.config.load_config", return_value=registry):
        overlay.config = DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY)
    with patch("teatree.core.overlay_loader._discover_overlays", return_value={FACTORY_OVERLAY: overlay}):
        text = render_review_request("Please review", ISSUE, overlay=FACTORY_OVERLAY)

    assert text == f"{REVIEW_REQUEST_MENTION} Please review {ISSUE}"


@pytest.mark.django_db
class TestTheInstanceShapesTheTitle:
    def test_a_raw_card_title_ships_as_the_declared_shape_and_passes_the_title_check(self) -> None:
        overlay = _shaping_overlay()
        branch = factory_branch_name(ticket_number="970", description=f"fix: {CARD_TITLE}")

        title = overlay.build_pr_title(branch=branch, subject=CARD_TITLE, body="", issue_url=ISSUE)
        verdict = overlay.validate_pr(title, auto_created_description(title, "", branch=branch), require_sections=False)

        assert title == f"fix: {CARD_TITLE} ({ISSUE})"
        assert verdict["errors"] == []

    def test_a_card_titled_with_a_type_only_the_instance_maps_ships_under_its_mapped_type(self) -> None:
        overlay = _shaping_overlay()
        overlay.config.mr_title_types = {**overlay.config.mr_title_types, "tidy": "chore"}
        subject = f"tidy: {CARD_TITLE}"

        branch = overlay.branch_name(ticket_number="970", description=subject)
        title = overlay.build_pr_title(branch=branch, subject=subject, body="", issue_url=ISSUE)

        assert branch.endswith("970-tidy-cart-page-shows-the-wrong-total")
        assert title == f"chore: {CARD_TITLE} ({ISSUE})"

    def test_the_description_first_line_is_checked_only_when_the_instance_asks(self) -> None:
        description = "## What\nthe change\n\n## Why\nthe reason"

        unchecked = DefaultOverlay().validate_pr("fix: x", description, require_sections=False)
        ConfigSetting.objects.set_value("mr_description_first_line_check", value=True)
        checked = DefaultOverlay().validate_pr("fix: x", description, require_sections=False)

        assert unchecked["errors"] == []
        assert any("first line" in error for error in checked["errors"])

    def test_with_no_declared_shape_the_card_title_is_kept(self) -> None:
        title = DefaultOverlay().build_pr_title(branch="970-fix-x", subject=CARD_TITLE, body="", issue_url=ISSUE)

        assert title == CARD_TITLE

    def test_a_template_naming_an_unknown_field_is_refused_when_declared(self) -> None:
        with pytest.raises(ValidationError, match="names scope"):
            DefaultOverlay().config.mr_title_template = "{type}({scope}): {description}"

    def test_the_instance_entry_declares_both_the_shape_and_the_pattern_the_title_is_checked_by(self) -> None:
        narrow = r"^(fix|feat)(\([^)]*\))?: .+"
        entry = {
            "mr_title_regex": narrow,
            "mr_title_template": "{type}: {description} ({issue_url})",
            "mr_title_types": {"chore": "fix"},
        }
        registry = SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: entry}})
        overlay = DefaultOverlay()
        with patch("teatree.config.load_config", return_value=registry):
            overlay.config = DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY)
        with patch("teatree.core.overlay_loader._discover_overlays", return_value={FACTORY_OVERLAY: overlay}):
            pattern = overlay.title_regex()
            title = overlay.build_pr_title(
                branch="970-chore-drop-dead-code", subject="Drop dead code", body="", issue_url=ISSUE
            )

        assert pattern == narrow
        assert title == f"fix: Drop dead code ({ISSUE})"


def test_the_intake_excludes_only_the_human_only_label_until_the_instance_names_more() -> None:
    assert DefaultOverlayConfig().exclude_labels == ["t3-human-only"]


def test_the_shipped_settings_set_no_retired_one(caplog: pytest.LogCaptureFixture) -> None:
    DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY)

    assert "retired" not in caplog.text


def test_a_declared_repository_is_recognised_by_its_remote_on_its_own_forge(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, [entry("shop", "acme/shop", forge="github"), entry("prices", "acme/prices")])

    patterns = DefaultOverlay().get_skill_metadata()["remote_patterns"]

    def recognised(remote: str) -> bool:
        return any(fnmatch(remote, pattern) for pattern in patterns)

    assert recognised("https://github.com/acme/shop.git")
    assert recognised("git@github.com:acme/shop.git")
    assert recognised("https://gitlab.com/acme/prices")
    assert not recognised("https://gitlab.com/acme/shop")
