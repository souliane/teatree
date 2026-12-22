"""A box that ran the install seed and nothing else — the state whose defaults-shape export is the shipped file."""

from teatree.core.models import ConfigSetting
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import seed_default_loops_and_prompts


def seed_an_untouched_box() -> None:
    """Loops, presets and schedules at their shipped rows, and the calendar pin the install adds cleared.

    The pin is a stored row the shipped file leaves empty, so it is the one thing an installed box exports
    that the file does not say.
    """
    seed_default_loops_and_prompts()
    seed_default_presets_and_schedules()
    ConfigSetting.objects.clear("active_loop_schedule")
