"""Which head a returned review verdict binds to when the branch moved.

A dispatch pins the head SHA when it arms the review, and the factory pushes to its own
PRs while that review runs. The recorder could only compare the reviewer's asserted SHA
against the pinned one, so a reviewer that judged the PR's CURRENT head was refused
exactly like one that wandered onto an unrelated tree.

The control these pin alongside the fix: a SHA that is on neither head is still refused.
"""

from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.modelkit.task_failure_taxonomy import HEAD_SUPERSEDED_PREFIX
from teatree.core.review.verdict_head_binding import resolve_verdict_head
from teatree.utils.pr_ref import PrRef

_SLUG = "souliane/teatree"
_PR_ID = 4716
_DISPATCH = "bf526560a1c4e7f80d329b6157ae4c02f8d1b3e9"
_LIVE = "21023d20d7f4b6c1590ae83f2d47c168b95a0e34"
_ELSEWHERE = "7c1d05e3aa4926fb8130d75e4f0c26a91bd83f57"


class _Probe:
    """A live-head probe recording its calls, so 'never read the forge' is assertable."""

    def __init__(self, read: LiveHeadRead) -> None:
        self.read = read
        self.calls: list[tuple[str, int, str]] = []

    def __call__(self, *, slug: str, pr_id: int, host_kind: str) -> LiveHeadRead:
        self.calls.append((slug, pr_id, host_kind))
        return self.read


def _resolve(asserted: str, probe: _Probe, *, dispatch: str = _DISPATCH) -> object:
    return resolve_verdict_head(
        asserted=asserted,
        dispatch_head=dispatch,
        pr=PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind="github"),
        read_live_head=probe,
    )


def _moved() -> _Probe:
    return _Probe(LiveHeadRead(sha=_LIVE, unreadable=False))


def _unmoved() -> _Probe:
    return _Probe(LiveHeadRead(sha=_DISPATCH, unreadable=False))


class TestTheDispatchHeadStillBindsWithoutAForgeRead:
    def test_the_asserted_dispatch_head_binds_and_never_reads_the_forge(self) -> None:
        probe = _moved()

        binding = _resolve(_DISPATCH, probe)

        assert binding.head == _DISPATCH
        assert binding.error == ""
        assert probe.calls == []

    def test_an_abbreviated_dispatch_head_binds_to_the_full_head(self) -> None:
        probe = _moved()

        binding = _resolve(_DISPATCH[:12], probe)

        assert binding.head == _DISPATCH
        assert probe.calls == []

    def test_an_omitted_head_is_refused_naming_the_dispatch_head(self) -> None:
        probe = _moved()

        binding = _resolve("", probe)

        assert binding.head == ""
        assert "reviewed_sha" in binding.error
        assert _DISPATCH in binding.error
        assert not binding.superseded
        assert probe.calls == []


class TestAVerdictAtTheLiveHeadIsRecordedThere:
    def test_the_live_head_binds_when_the_branch_advanced(self) -> None:
        probe = _moved()

        binding = _resolve(_LIVE, probe)

        assert binding.head == _LIVE
        assert binding.error == ""
        assert probe.calls == [(_SLUG, _PR_ID, "github")]

    def test_an_abbreviated_live_head_binds_to_the_full_live_head(self) -> None:
        binding = _resolve(_LIVE[:12], _moved())

        assert binding.head == _LIVE
        assert binding.error == ""

    def test_an_assertion_longer_than_the_live_head_never_binds(self) -> None:
        binding = _resolve(f"{_LIVE}0", _moved())

        assert binding.head == ""
        assert binding.superseded
        assert binding.retry_head == _LIVE

    def test_a_sha_shorter_than_gits_abbreviation_floor_never_binds(self) -> None:
        # Six chars could prefix an unrelated tree; the floor is the whole guard.
        binding = _resolve(_LIVE[:6], _moved())

        assert binding.head == ""
        assert binding.error != ""


class TestAWanderedReviewerIsStillRefused:
    """The control: the fix must not read as 'accept whatever the reviewer says'."""

    def test_an_unrelated_sha_on_an_unmoved_head_is_refused(self) -> None:
        binding = _resolve(_ELSEWHERE, _unmoved())

        assert binding.head == ""
        assert _ELSEWHERE in binding.error
        assert _DISPATCH in binding.error
        assert not binding.superseded

    def test_an_unrelated_sha_on_a_moved_head_is_refused_as_superseded(self) -> None:
        binding = _resolve(_ELSEWHERE, _moved())

        assert binding.head == ""
        assert binding.error.startswith(HEAD_SUPERSEDED_PREFIX)
        assert binding.superseded


class TestAnUnreadableForgeRefusesRatherThanGuesses:
    def test_an_unreadable_live_head_is_refused_and_is_not_a_supersede(self) -> None:
        binding = _resolve(_ELSEWHERE, _Probe(LiveHeadRead(sha="", unreadable=True)))

        assert binding.head == ""
        assert binding.error != ""
        # Not superseded: nothing proved the head moved, so the claim must survive.
        assert not binding.superseded
        assert not binding.error.startswith(HEAD_SUPERSEDED_PREFIX)

    def test_a_forge_abbreviation_cannot_bind_or_prove_supersession(self) -> None:
        binding = _resolve(_LIVE, _Probe(LiveHeadRead(sha=_LIVE[:10], unreadable=False)))

        assert binding.head == ""
        assert binding.error
        assert not binding.superseded


class TestTheBoundHeadIsSpelledAsTheSourceSpelledIt:
    """The bound head is re-compared against the source spelling, so a case fold diverges.

    The pre-fix recorder wrote the dispatch head verbatim. A bound head that is silently
    lowercased compares unequal to it, so an UNMOVED head reads as a rebind and restamps
    the resolver key with a spelling the source never used.
    """

    def test_an_upper_case_dispatch_head_binds_verbatim(self) -> None:
        binding = resolve_verdict_head(
            asserted=_DISPATCH,
            dispatch_head=_DISPATCH.upper(),
            pr=PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind="github"),
            read_live_head=_moved(),
        )

        assert binding.head == _DISPATCH.upper()

    def test_an_upper_case_live_head_binds_verbatim(self) -> None:
        binding = _resolve(_LIVE, _Probe(LiveHeadRead(sha=_LIVE.upper(), unreadable=False)))

        assert binding.head == _LIVE.upper()

    def test_an_upper_case_live_head_that_matches_the_pinned_one_is_not_a_supersede(self) -> None:
        binding = _resolve(_ELSEWHERE, _Probe(LiveHeadRead(sha=_DISPATCH.upper(), unreadable=False)))

        assert not binding.superseded


class TestAReviewWithNoPinnedHeadBindsToTheLiveHeadOrIsReArmed:
    """An issue-anchored ticket's own PR: no claim pinned a head, so only the live head counts."""

    def _resolve_unpinned(self, asserted: str, probe: _Probe) -> object:
        return resolve_verdict_head(
            asserted=asserted,
            dispatch_head="",
            pr=PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind="github"),
            read_live_head=probe,
        )

    def test_the_live_head_binds(self) -> None:
        assert self._resolve_unpinned(_LIVE, _moved()).head == _LIVE

    def test_a_judged_head_the_pr_no_longer_points_at_is_superseded_and_names_both_heads(self) -> None:
        binding = self._resolve_unpinned(_ELSEWHERE, _moved())

        assert binding.head == ""
        assert binding.superseded
        assert binding.error.startswith(HEAD_SUPERSEDED_PREFIX)
        assert _LIVE[:8] in binding.error
        assert _ELSEWHERE[:8] in binding.error
        assert "()" not in binding.error

    def test_no_refusal_prints_an_empty_dispatched_head(self) -> None:
        unreadable = self._resolve_unpinned(_ELSEWHERE, _Probe(LiveHeadRead(sha="", unreadable=True)))
        omitted = self._resolve_unpinned("", _moved())

        for binding in (unreadable, omitted):
            assert binding.error
            assert "()" not in binding.error
            assert f"{_SLUG}#{_PR_ID}" in binding.error


class TestALegacyShortDispatchHeadIsNeverBoundAndNeverReadAsAMove:
    def test_an_assertion_equal_to_the_short_head_binds_the_full_live_head(self) -> None:
        probe = _unmoved()

        binding = _resolve(_DISPATCH[:10], probe, dispatch=_DISPATCH[:10])

        assert binding.head == _DISPATCH
        assert binding.error == ""
        assert probe.calls == [(_SLUG, _PR_ID, "github")]

    def test_an_unrelated_sha_on_an_unmoved_head_is_a_wrong_head_not_a_move(self) -> None:
        binding = _resolve(_ELSEWHERE, _unmoved(), dispatch=_DISPATCH[:10])

        assert binding.head == ""
        assert not binding.superseded
        assert binding.retry_head == _DISPATCH

    def test_a_real_move_still_supersedes_the_short_head(self) -> None:
        binding = _resolve(_ELSEWHERE, _moved(), dispatch=_DISPATCH[:10])

        assert binding.superseded
        assert binding.retry_head == _LIVE
