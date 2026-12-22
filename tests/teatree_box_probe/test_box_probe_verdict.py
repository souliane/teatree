"""A red owner-ask-stalled row is progress to report, not a failed deploy; any other red row still fails it."""

from io import StringIO
from unittest.mock import patch

from django.core.management import call_command

from teatree.box_probe.box_probe_rows import OWNER_ASK_STALLED_CHECK, Row, State

STALLED = Row(OWNER_ASK_STALLED_CHECK, State.RED, "ask:3 flagged 40 min ago, no worker")
BROKEN = Row("secrets", State.RED, "2 stored entries do not decrypt")
FINE = Row("slack", State.OK, "auth.test ok")


def _probe(*rows: Row) -> tuple[int, str]:
    out = StringIO()
    code = 0
    with patch("teatree.box_probe.box_probe.collect", return_value=list(rows)):
        try:
            call_command("box", "probe", stdout=out)
        except SystemExit as exit_:
            code = int(exit_.code or 0)
    return code, out.getvalue()


class TestTheProbeVerdict:
    def test_a_stalled_ask_alone_does_not_fail_it_and_the_row_is_still_printed_red(self) -> None:
        code, printed = _probe(FINE, STALLED)

        assert code == 0
        assert f"{OWNER_ASK_STALLED_CHECK}\tred\t" in printed

    def test_another_red_row_beside_a_stalled_ask_still_fails_it(self) -> None:
        assert _probe(STALLED, BROKEN)[0] == 1

    def test_a_red_row_alone_fails_it(self) -> None:
        assert _probe(FINE, BROKEN)[0] == 1
