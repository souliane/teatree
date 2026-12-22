"""The doctor's reading of the metered lane — a split harness.

An unknown the governor cannot resolve for itself, made VISIBLE rather than silently wrong:
a per-overlay lane the whole-box probe deliberately does not model.
"""

import io
from contextlib import redirect_stdout
from unittest.mock import patch

from django.test import TestCase

from teatree.cli.doctor.checks_metered_lane import check_overlay_harness_agreement


def _run(check) -> str:
    """Run *check* and return what it printed — the doctor's surface IS its output."""
    stream = io.StringIO()
    with redirect_stdout(stream):
        assert check() is True, "the metered-lane reading is advisory and never reddens the run"
    return stream.getvalue()


def _harnesses(by_overlay: dict[str, str]):
    return patch("teatree.cli.doctor.checks_metered_lane._harness_by_overlay", return_value=dict(by_overlay))


class OverlayHarnessAgreementDoctorCheckTests(TestCase):
    """The governor probes ONCE per drain, so a per-overlay lane would be silently wrong."""

    def test_disagreeing_overlays_warn_that_the_lane_is_not_modelled(self) -> None:
        with _harnesses({"alpha": "claude_sdk", "beta": "pydantic_ai"}):
            output = _run(check_overlay_harness_agreement)

        assert "WARN" in output
        assert "alpha" in output
        assert "beta" in output

    def test_control_agreeing_overlays_are_silent(self) -> None:
        with _harnesses({"alpha": "pydantic_ai", "beta": "pydantic_ai"}):
            assert "WARN" not in _run(check_overlay_harness_agreement)

    def test_control_a_single_overlay_is_silent(self) -> None:
        with _harnesses({"alpha": "pydantic_ai"}):
            assert "WARN" not in _run(check_overlay_harness_agreement)

    def test_control_an_unreadable_overlay_registry_never_warns(self) -> None:
        with patch(
            "teatree.cli.doctor.checks_metered_lane._harness_by_overlay",
            side_effect=RuntimeError("entry points unreadable"),
        ):
            assert "WARN  Registered overlays disagree" not in _run(check_overlay_harness_agreement)
