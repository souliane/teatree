import io

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.loop.self_improve import UnimplementedTierError


class TestLoopSelfImproveRefusesAnUnbuiltTier(TestCase):
    def test_exits_2_and_names_the_tier(self) -> None:
        for tier in ("medium", "expensive", "phase-99-future"):
            with self.subTest(tier=tier):
                err = io.StringIO()
                with pytest.raises(SystemExit) as raised:
                    call_command("loop_self_improve", tier=tier, stderr=err)

                assert raised.value.code == 2
                assert str(UnimplementedTierError(tier)) in err.getvalue()
