"""What each shipped loop and preset is called and does, in the words a person reads: one definition for every page."""

from collections.abc import Mapping
from types import MappingProxyType

from teatree.core.models.mode_shape import BACKUP_LOOP

#: Loop name -> its title and one sentence of at most 100 characters.
LOOP_WORDS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "arch_review": ("Architecture review", "Reviews the design of the whole codebase."),
        "backlog_sweep": ("Backlog tidying", "Groups related tickets and asks which ones can be closed."),
        BACKUP_LOOP: ("Database backup", "Backs up the database and removes old backups."),
        "directive_loop": ("Standing orders", "Carries out the rules you gave for always."),
        "dispatch": ("Start agents", "Gives waiting work to an agent and sends you its questions."),
        "docs_refresh": ("Documentation", "Updates pages that fell behind the code."),
        "dogfood": ("Setup check", "Checks once a day that a workspace can still be set up."),
        "dream": ("Learning", "Sorts what the agents learned during the day."),
        "evals": ("Agent tests", "Tests whether the agents still follow their instructions."),
        "followup": ("Follow-up", "Takes on new tickets and reminds people of open reviews."),
        "housekeeping": ("Housekeeping", "Updates the local code and compares the board with the issue tracker."),
        "inbox": ("Messages", "Reads new messages and passes them on."),
        "issue_implementer": ("Backlog", "Picks tickets from the backlog and starts them."),
        "news": ("News", "Looks for news that could make TeaTree better."),
        "resource_pressure": ("Disk and memory", "Frees disk space and memory when they run short."),
        "review": ("Reviews", "Reviews open pull requests."),
        "ship": ("Merging", "Takes approved pull requests to the merge."),
        "smoke_short": ("Self-test", "Tries out the way of a ticket, without a person and without a merge."),
        "snapshot_warmer": ("Test databases", "Keeps fresh copies of the test databases, so that work starts fast."),
        "tickets": ("Tickets", "Reads the issue tracker and keeps the board up to date."),
    }
)

#: Preset name -> its title and what it is for.
PRESET_WORDS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "present": ("Present", "Everything runs, and TeaTree may write to colleagues in your name."),
        "afk": ("Away", "The work goes on, and nothing is said in your name."),
        "maintenance": ("Maintenance", "Finishes open pull requests and looks after the server. No new tickets."),
        "token-outage": ("Saving tokens", "Only the loops that use no AI run."),
        "off": ("Off", "Nothing runs."),
        "auto": ("Follow the schedule", ""),
    }
)


def _named(name: str) -> str:
    return name.replace("_", " ").replace("-", " ").strip().capitalize() or name


def loop_title(name: str) -> str:
    return LOOP_WORDS[name][0] if name in LOOP_WORDS else _named(name)


def loop_sentence(name: str, description: str = "") -> str:
    """What *name* does in one sentence; a loop somebody added says it in the first sentence of its description."""
    return LOOP_WORDS[name][1] if name in LOOP_WORDS else description.partition(". ")[0].strip()


def preset_title(name: str) -> str:
    return PRESET_WORDS[name][0] if name in PRESET_WORDS else _named(name)


def preset_sentence(name: str, description: str = "") -> str:
    return PRESET_WORDS[name][1] if name in PRESET_WORDS else description


__all__ = ["LOOP_WORDS", "PRESET_WORDS", "loop_sentence", "loop_title", "preset_sentence", "preset_title"]
