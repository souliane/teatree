"""Value semantics, head refs and host identity of a pull or merge request."""

import dataclasses

import pytest

from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url


class TestPrRefValueObject:
    def test_host_kind_defaults_to_gitlab(self) -> None:
        assert PrRef(slug="owner/repo", pr_id=7).host_kind == "gitlab"

    def test_is_frozen(self) -> None:
        ref = PrRef(slug="owner/repo", pr_id=7)
        with pytest.raises(dataclasses.FrozenInstanceError):
            ref.pr_id = 8  # ty: ignore[invalid-assignment] — the assignment IS the assertion: asserted to raise.

    def test_is_slotted_no_instance_dict(self) -> None:
        # ``slots=True`` — the object carries no ``__dict__``, so a typo'd attribute
        # cannot be silently attached (it would mask a real field).
        assert not hasattr(PrRef(slug="owner/repo", pr_id=7), "__dict__")

    def test_value_equality(self) -> None:
        assert PrRef(slug="o/r", pr_id=1, host_kind="gitlab") == PrRef(slug="o/r", pr_id=1, host_kind="gitlab")
        assert PrRef(slug="o/r", pr_id=1) != PrRef(slug="o/r", pr_id=2)


class TestPrRefHeadRef:
    @pytest.mark.parametrize(
        ("host_kind", "expected"),
        [("github", "refs/pull/7/head"), ("gitlab", "refs/merge-requests/7/head"), ("gitea", "")],
    )
    def test_each_forge_publishes_the_head_under_its_own_pseudo_ref(self, host_kind: str, expected: str) -> None:
        assert PrRef(slug="o/r", pr_id=7, host_kind=host_kind).head_ref == expected


class TestTheSameRequestIsReadOnOneSpellingOfItsHost:
    @pytest.mark.parametrize(
        "address", ["http://www.github.com/acme/repo/pull/12", "https://GitHub.com:443/acme/repo/pull/12"]
    )
    def test_a_www_or_port_spelling_of_the_host_names_the_same_request(self, address: str) -> None:
        recorded = pr_ref_from_url("https://github.com/acme/repo/pull/12")
        spelled = pr_ref_from_url(address)

        assert recorded is not None
        assert spelled is not None
        assert spelled.host == "github.com"
        assert spelled.same_pr(recorded)

    def test_the_same_project_and_number_on_another_host_is_another_request(self) -> None:
        recorded = pr_ref_from_url("https://gitlab.com/group/project/-/merge_requests/42")
        elsewhere = pr_ref_from_url("https://gitlab.example.test/group/project/-/merge_requests/42")

        assert recorded is not None
        assert elsewhere is not None
        assert not elsewhere.same_pr(recorded)


class TestEverySpellingOfAProjectNamesOneRequest:
    @pytest.mark.parametrize("host_kind", ["gitlab", "github"])
    @pytest.mark.parametrize("spelled", ["Acme/Repo", "acme%2Frepo", "/acme/repo.git", " acme/repo "])
    def test_the_same_number_in_any_spelling_of_the_project_is_the_same_request(
        self, host_kind: str, spelled: str
    ) -> None:
        assert PrRef(spelled, 12, host_kind).same_pr(PrRef("acme/repo", 12, host_kind))
