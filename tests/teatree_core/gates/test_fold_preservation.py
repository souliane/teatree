"""``fold_body`` / ``check_fold_preserved`` — the never-close-for-real guarantee.

The backlog sweep groups aggressively and closes nothing for real: a member row is
retired only once its substance lives in an existing host. These pin the two halves of
that guarantee — the fold carries the body verbatim, and the check refuses a host body
that summarised instead of moving it (the discard a "real closure" actually is).
"""

from teatree.core.gates.fold_preservation import check_fold_preserved, fold_body, fold_marker

_MEMBER_BODY = """## The problem

`apply_lane_ceiling` drops force-keep items that were re-added after the cut.

## Acceptance

- A re-added force-keep item survives the ceiling.
"""

_HOST_BODY = """## The lane ceiling is applied twice

The ceiling runs before and after the force-keep pass.
"""


class TestFoldBody:
    def test_every_member_line_lands_in_the_host_body(self) -> None:
        folded = fold_body(
            host_body=_HOST_BODY,
            member_ref="#4247",
            member_title="force-keep items are dropped",
            member_body=_MEMBER_BODY,
        )
        for line in (line.strip() for line in _MEMBER_BODY.splitlines() if line.strip()):
            assert line in folded

    def test_the_host_body_survives_the_fold(self) -> None:
        folded = fold_body(host_body=_HOST_BODY, member_ref="#4247", member_title="t", member_body=_MEMBER_BODY)
        assert "The ceiling runs before and after the force-keep pass." in folded

    def test_the_fold_is_recorded_under_the_member_ref(self) -> None:
        folded = fold_body(host_body=_HOST_BODY, member_ref="#4247", member_title="t", member_body=_MEMBER_BODY)
        assert fold_marker("#4247") in folded

    def test_refolding_the_same_member_does_not_duplicate_it(self) -> None:
        once = fold_body(host_body=_HOST_BODY, member_ref="#4247", member_title="t", member_body=_MEMBER_BODY)
        twice = fold_body(host_body=once, member_ref="#4247", member_title="t", member_body=_MEMBER_BODY)
        assert twice == once

    def test_a_second_member_folds_alongside_the_first(self) -> None:
        once = fold_body(host_body=_HOST_BODY, member_ref="#4247", member_title="t", member_body=_MEMBER_BODY)
        twice = fold_body(host_body=once, member_ref="#4150", member_title="u", member_body="A second idea.")
        assert fold_marker("#4247") in twice
        assert fold_marker("#4150") in twice
        assert "A second idea." in twice

    def test_an_empty_host_body_folds_without_leading_blanks(self) -> None:
        folded = fold_body(host_body="", member_ref="#4247", member_title="t", member_body=_MEMBER_BODY)
        assert folded.startswith(fold_marker("#4247"))


_RICH_MEMBER = """## The problem

See #4247 for the original report — `fold_body` never checked anything beyond raw
lines, confirmed in `src/teatree/core/gates/fold_preservation.py:44`.

## Acceptance

- A rewrite that reflows this prose still passes the check.
"""

_EVERGREEN_REWRITE = (
    "## Unified description\n\n"
    "This host now folds in the report from #4247 and the fix landed at "
    "src/teatree/core/gates/fold_preservation.py:44. A rewrite that "
    "reflows this prose still passes the check.\n"
)


class TestStrictCheck:
    """``strict=True`` is the whole-body proof: every line of the member's body must be in the host."""

    def test_a_body_produced_by_fold_body_is_preserved(self) -> None:
        folded = fold_body(host_body=_HOST_BODY, member_ref="#4247", member_title="t", member_body=_MEMBER_BODY)
        assert check_fold_preserved(member_body=_MEMBER_BODY, host_body=folded, strict=True) == ""

    def test_a_summarised_fold_is_refused(self) -> None:
        lossy = f"{_HOST_BODY}\n\n{fold_marker('#4247')} — force-keep items are dropped\n\nSee #4247.\n"
        refusal = check_fold_preserved(member_body=_MEMBER_BODY, host_body=lossy, strict=True)
        assert refusal != ""
        assert "discarded" in refusal

    def test_the_refusal_names_what_was_dropped(self) -> None:
        lossy = f"{_HOST_BODY}\n\n## Acceptance\n"
        refusal = check_fold_preserved(member_body=_MEMBER_BODY, host_body=lossy, strict=True)
        assert "## The problem" in refusal

    def test_reindentation_is_not_a_loss(self) -> None:
        host = "\n".join(f"    {line}" for line in _MEMBER_BODY.splitlines())
        assert check_fold_preserved(member_body=_MEMBER_BODY, host_body=host, strict=True) == ""

    def test_an_empty_member_body_has_nothing_to_lose(self) -> None:
        assert check_fold_preserved(member_body="   \n\n", host_body=_HOST_BODY, strict=True) == ""

    def test_a_reflowed_rewrite_is_refused(self) -> None:
        """The structure is all there, but the lines are not: the literal proof still refuses."""
        refusal = check_fold_preserved(member_body=_RICH_MEMBER, host_body=_EVERGREEN_REWRITE, strict=True)
        assert refusal != ""
        assert "discarded" in refusal

    def test_the_refusal_points_at_the_default_check(self) -> None:
        refusal = check_fold_preserved(member_body=_RICH_MEMBER, host_body=_EVERGREEN_REWRITE, strict=True)
        assert "without `--strict`" in refusal

    def test_a_prose_only_member_is_checked_line_by_line(self) -> None:
        member = "Just some prose, no structure at all."
        assert check_fold_preserved(member_body=member, host_body="Unrelated.", strict=True) != ""
        assert check_fold_preserved(member_body=member, host_body=f"## Host\n\n{member}\n", strict=True) == ""


class TestEvergreenIsTheDefault:
    """Default: a rewrite may reflow prose as long as every link, AC bullet and citation survives.

    A host that reads as one rewrite, not a dated append, changes line boundaries by
    construction — these pin that it keeps every link, AC bullet and file:line citation
    somewhere, and that dropping any one of them still refuses.
    """

    def test_a_body_produced_by_fold_body_is_preserved(self) -> None:
        folded = fold_body(host_body=_HOST_BODY, member_ref="#4247", member_title="t", member_body=_MEMBER_BODY)
        assert check_fold_preserved(member_body=_MEMBER_BODY, host_body=folded) == ""

    def test_a_genuine_rewrite_that_keeps_every_item_passes(self) -> None:
        assert check_fold_preserved(member_body=_RICH_MEMBER, host_body=_EVERGREEN_REWRITE) == ""

    def test_dropping_the_bare_ref_still_refuses(self) -> None:
        rewrite = (
            "## Unified description\n\n"
            "The fix landed at src/teatree/core/gates/fold_preservation.py:44. A rewrite "
            "that reflows this prose still passes the check.\n"
        )
        refusal = check_fold_preserved(member_body=_RICH_MEMBER, host_body=rewrite)
        assert "link" in refusal
        assert "#4247" in refusal

    def test_dropping_the_file_line_citation_still_refuses(self) -> None:
        rewrite = (
            "## Unified description\n\n"
            "This host now folds in the report from #4247. A rewrite that "
            "reflows this prose still passes the check.\n"
        )
        refusal = check_fold_preserved(member_body=_RICH_MEMBER, host_body=rewrite)
        assert "file:line citation" in refusal
        assert "fold_preservation.py:44" in refusal

    def test_dropping_the_acceptance_bullet_still_refuses(self) -> None:
        rewrite = (
            "## Unified description\n\n"
            "This host now folds in the report from #4247 and the fix landed at "
            "src/teatree/core/gates/fold_preservation.py:44.\n"
        )
        refusal = check_fold_preserved(member_body=_RICH_MEMBER, host_body=rewrite)
        assert "acceptance criterion" in refusal
        assert "reflows this prose" in refusal

    def test_a_prose_only_member_is_refused_because_nothing_can_be_checked(self) -> None:
        """Nothing structural to check must never read as nothing lost, whatever the host holds."""
        member = "Just some prose, no structure at all."
        for host in ("Unrelated.", "", f"## Host\n\n{member}\n"):
            refusal = check_fold_preserved(member_body=member, host_body=host)
            assert "no links, acceptance criteria or file:line citations" in refusal
            assert "--strict" in refusal

    def test_an_empty_member_body_has_nothing_to_lose(self) -> None:
        assert check_fold_preserved(member_body="   \n\n", host_body="Unrelated.") == ""

    def test_a_longer_numeric_token_does_not_satisfy_a_shorter_citation(self) -> None:
        """``#42`` must not read as preserved just because the host happens to contain ``#4247``."""
        member_body = "See issue #42 and docs/notes.md:7 for the full context."
        host_body = "Unrelated: see #4247 and docs/notes.md:77 instead."

        refusal = check_fold_preserved(member_body=member_body, host_body=host_body)

        assert "#42" in refusal
        assert "docs/notes.md:7" in refusal
