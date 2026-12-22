from functools import partial
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.instance_label_backfill import InstanceLabelBackfill
from tests._factory_label_forge_kit import BILLINGAPI, BOT, TOKENS, FakeGitLab

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("factory_scene")]


_UNMARKED = [
    f"https://gitlab.com/{BILLINGAPI}/-/merge_requests/1",
    f"https://gitlab.com/{BILLINGAPI}/-/issues/2",
    f"https://gitlab.com/{BILLINGAPI}/-/issues/5",
]


@pytest.fixture
def forge() -> FakeGitLab:
    forge = FakeGitLab()
    forge.add("merge_requests", 1)
    forge.add("issues", 2, labels=("backend",))
    forge.add("merge_requests", 3, labels=("factory::kube-box",))
    forge.add("issues", 4, author="a-colleague")
    forge.add("issues", 5, labels=("factory::parked",))
    return forge


def _run(forge: FakeGitLab, *args: str, tokens: dict[str, str] = TOKENS) -> str:
    out = StringIO()
    with (
        patch.object(DefaultOverlayConfig, "_read_secret", side_effect=tokens.__getitem__),
        patch("teatree.ticket_intake.instance_label_backfill.declared_identities_for_url", return_value=(BOT,)),
        patch(
            "teatree.ops.management.commands.backfill_instance_labels.InstanceLabelBackfill",
            partial(InstanceLabelBackfill, client=forge.client()),
        ),
    ):
        call_command("backfill_instance_labels", *args, stdout=out)
    return out.getvalue()


class TestInstanceLabelBackfill:
    def test_the_dry_run_lists_the_bots_unmarked_items_and_writes_nothing(self, forge: FakeGitLab) -> None:
        out = _run(forge)

        assert forge.puts == []
        assert all(url in out for url in _UNMARKED)
        assert "3 item(s) would label" in out

    def test_apply_labels_only_the_bots_unmarked_items_with_the_unmarked_owners_label(self, forge: FakeGitLab) -> None:
        _run(forge, "--apply")

        assert sorted(forge.puts) == sorted(_UNMARKED)
        assert forge.items[BILLINGAPI, "merge_requests", 1]["labels"] == ["factory::vm-box"]
        assert forge.items[BILLINGAPI, "merge_requests", 3]["labels"] == ["factory::kube-box"]
        assert _run(forge).endswith("0 item(s) would label\n")

    def test_an_unmarked_owner_that_is_no_box_name_refuses_before_any_read(self, forge: FakeGitLab) -> None:
        with (
            patch.object(get_overlay(FACTORY_OVERLAY).config, "factory_unmarked_owner", ""),
            pytest.raises(CommandError, match="factory_unmarked_owner"),
        ):
            _run(forge)

    def test_a_repo_with_no_bot_credential_is_named_and_nothing_is_written(self, forge: FakeGitLab) -> None:
        with pytest.raises(CommandError, match="gitlab_factory_bot_token"):
            _run(forge, "--apply", tokens={**TOKENS, "gitlab_factory_bot_token": ""})

        assert forge.puts == []

    def test_a_label_gitlab_does_not_confirm_stops_the_backfill(self, forge: FakeGitLab) -> None:
        forge.drops_writes = True

        with pytest.raises(CommandError, match="did not confirm factory::vm-box"):
            _run(forge, "--apply")
