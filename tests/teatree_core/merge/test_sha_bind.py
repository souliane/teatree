"""The SHA-bind predicate: clearance binds to the exact reviewed tree (§17.4.3 step 2)."""

from unittest.mock import Mock

import pytest

from teatree.core.merge.sha_bind import read_at_live_head, verify_sha_bound
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError

_SHA_A = "a" * 40
_SHA_B = "b" * 40


class TestVerifyShaBound:
    def test_matched_sha_is_bound(self) -> None:
        assert verify_sha_bound(_SHA_A, _SHA_A) is True

    def test_moved_sha_is_not_bound(self) -> None:
        assert verify_sha_bound(_SHA_A, _SHA_B) is False

    def test_comparison_is_case_insensitive(self) -> None:
        assert verify_sha_bound(_SHA_A.upper(), _SHA_A) is True

    def test_surrounding_whitespace_is_stripped(self) -> None:
        assert verify_sha_bound(f"  {_SHA_A}  ", _SHA_A) is True

    def test_empty_cleared_is_never_bound(self) -> None:
        assert verify_sha_bound("", _SHA_A) is False

    def test_empty_live_is_never_bound(self) -> None:
        assert verify_sha_bound(_SHA_A, "") is False


class TestReadAtLiveHead:
    def test_a_steady_head_is_read_once_before_and_once_after_the_read(self) -> None:
        read_head = Mock(return_value=_SHA_A)

        assert read_at_live_head(read_head, lambda: ["a.py"]) == (_SHA_A, ["a.py"])
        assert read_head.call_count == 2

    def test_a_head_that_moves_during_the_read_refuses(self) -> None:
        with pytest.raises(EvidenceUnavailableError):
            read_at_live_head(Mock(side_effect=[_SHA_A, _SHA_B]), lambda: ["a.py"])

    def test_an_unreadable_head_refuses_without_reading(self) -> None:
        read = Mock()

        with pytest.raises(EvidenceUnavailableError):
            read_at_live_head(Mock(return_value=""), read)
        read.assert_not_called()
