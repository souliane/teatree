"""A merge request's review exclusion is read from its source branch, from the payload or else one forge read."""

from typing import TYPE_CHECKING, cast

from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.core.review.review_exclusion import UNREAD_SOURCE_BRANCH, exclusion_reason
from teatree.seam_default.overlay import DefaultOverlay
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

URL = "https://gitlab.example.test/team/service/-/merge_requests/7"
RELEASE = "it is a pin or release request"


class _Forge:
    def __init__(self, facts: RawAPIDict) -> None:
        self.facts = facts
        self.reads: list[tuple[str, int]] = []

    def fetch_pr_ownership_facts(self, *, slug: str, pr_id: int) -> RawAPIDict:
        self.reads.append((slug, pr_id))
        return self.facts

    @property
    def host(self) -> "CodeHostBackend":
        return cast("CodeHostBackend", self)


class TestTheExclusionReadsTheSourceBranch(TestCase):
    def setUp(self) -> None:
        self.overlay = DefaultOverlay()
        ConfigSetting.objects.set_value("pin_release_branch_prefixes", ["pin/", "release/"])

    def test_a_payload_naming_a_release_branch_is_left_to_devops_without_a_forge_read(self) -> None:
        forge = _Forge({})

        reason = exclusion_reason(self.overlay, URL, {"source_branch": "release/2.0"}, host=forge.host)

        assert (reason, forge.reads) == (RELEASE, [])

    def test_a_payload_naming_no_branch_takes_it_from_one_forge_read(self) -> None:
        pinned, ordinary = _Forge({"source_branch": "pin/backend-2.4"}), _Forge({"headRefName": "fix/export"})

        assert exclusion_reason(self.overlay, URL, {"title": "x"}, host=pinned.host) == RELEASE
        assert exclusion_reason(self.overlay, URL, {"title": "x"}, host=ordinary.host) == ""
        assert pinned.reads == ordinary.reads == [("team/service", 7)]

    def test_a_branch_neither_the_payload_nor_the_forge_names_leaves_it_alone(self) -> None:
        assert exclusion_reason(self.overlay, URL, {}, host=_Forge({}).host) == UNREAD_SOURCE_BRANCH
        assert exclusion_reason(self.overlay, URL, {}) == UNREAD_SOURCE_BRANCH

    def test_with_no_overlay_nothing_is_excluded_and_nothing_is_read(self) -> None:
        forge = _Forge({"source_branch": "release/2.0"})

        assert (exclusion_reason(None, URL, {}, host=forge.host), forge.reads) == ("", [])
