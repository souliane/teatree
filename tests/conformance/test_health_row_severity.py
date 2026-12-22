"""Finding rows follow the same severity vocabulary as every other ac-ui badge."""

import pytest
from ac_ui.components.feedback import STATUS_TONES
from django.template.loader import render_to_string
from django.utils import timezone

from tests.teatree_dash.ac_markup import badges


@pytest.mark.parametrize("variant", ["issue", "incident"])
def test_finding_rows_follow_a_change_in_the_shared_severity_scale(
    monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    monkeypatch.setitem(STATUS_TONES, "warning", "danger")
    monkeypatch.setitem(STATUS_TONES, "error", "neutral")
    for severity, tone in (("warning", "danger"), ("error", "neutral")):
        row = {"severity": severity, "last_seen": timezone.now()}
        html = render_to_string("dash/components/finding_row.html", {"variant": variant, "row": row})
        assert [found for _word, _value, found, _title in badges(html)] == [tone]
        assert ("data-ui-attention" in html) == (tone == "danger")
