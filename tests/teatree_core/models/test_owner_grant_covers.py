"""``covering`` and ``naming`` are two entry points over one definition of "a grant covers this gate"."""

from django.test import TestCase

from teatree.core.models.owner_grant import ALL_GATES, GrantScope, GrantWitness, OwnerGrant

_SUBJECT = "https://gitlab.com/org/repo/-/issues/73"
_OTHER = "https://gitlab.com/org/repo/-/issues/134"

#: (what it is, the grant's gates, the grant's subject, the gate asked, the subject asked, covering, naming)
_CASES = (
    ("a wildcard on the subject", (ALL_GATES,), _SUBJECT, "held_file", _SUBJECT, True, False),
    ("a named gate on the subject", ("held_file",), _SUBJECT, "held_file", _SUBJECT, True, True),
    ("a wildcard on every subject", (ALL_GATES,), "", "held_file", _SUBJECT, True, False),
    ("a named gate on every subject", ("held_file",), "", "held_file", _SUBJECT, True, False),
    ("the note gate on its issue", ("raw_issue_write",), _SUBJECT, "raw_issue_write", _SUBJECT, True, True),
    ("an alias of the gate", ("raw_merge",), _SUBJECT, "out_of_band_merge", _SUBJECT, True, True),
    (
        "a gate no grant can pass",
        ("protect_default_branch",),
        _SUBJECT,
        "protect_default_branch",
        _SUBJECT,
        False,
        False,
    ),
    ("another subject", ("held_file",), _SUBJECT, "held_file", _OTHER, False, False),
    ("subjects in their canonical form", ("held_file",), f"{_SUBJECT}/", "held_file", _SUBJECT.upper(), True, True),
)


def _grant(gates: tuple[str, ...], subject: str, *, found: bool = True) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote="yes, do it",
        source="slack:C1:1.1",
        recorded_by="slack-listener:U1",
        scope=GrantScope(gates=gates, subject=subject),
        witness=GrantWitness(quote_found=found),
    )


class OwnerGrantCoversTest(TestCase):
    def test_both_entry_points_apply_the_one_definition(self) -> None:
        for what, gates, subject, gate, asked, covering, naming in _CASES:
            with self.subTest(what):
                grant = _grant(gates, subject)

                assert (OwnerGrant.objects.covering(gate, [asked]) == grant) is covering
                assert (OwnerGrant.objects.naming(gate, asked) == grant) is naming

                grant.delete()

    def test_a_grant_whose_quote_is_not_found_is_covered_by_neither(self) -> None:
        _grant(("held_file",), _SUBJECT, found=False)

        assert OwnerGrant.objects.covering("held_file", [_SUBJECT]) is None
        assert OwnerGrant.objects.naming("held_file", _SUBJECT) is None

    def test_naming_a_blank_subject_finds_nothing(self) -> None:
        _grant(("raw_issue_write",), "")

        assert OwnerGrant.objects.naming("raw_issue_write", "") is None
        assert OwnerGrant.objects.naming("raw_issue_write", "   ") is None
