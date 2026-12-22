"""Harness ambient context is not the owner's words.

The Claude Code harness appends ``<system-reminder>…</system-reminder>`` blocks (the
CLAUDE.md body, the MEMORY.md index, the available-skills listing) to the owner's
transcript entries. Those blocks carry many topic keywords that are NOT anything the
owner said — e.g. a MEMORY.md index line naming ``feedback_blog_*`` contains the word
``blog`` — so :func:`strip_ambient_context` drops them before a gate reads the owner's
messages.
"""

import subprocess
import sys
from pathlib import Path

from hooks.scripts.skill_loader_input import _AMBIENT_STRIP_MAX_CHARS, strip_ambient_context

# The exact ambient shape that over-fired a keyword gate.
_MEMORY_INDEX_AMBIENT = (
    "<system-reminder>\n"
    "# claudeMd\n"
    "Codebase instructions below.\n"
    "- [feedback_example.md] — Blog drafts: an example note\n"
    "Available skills: ac-writing-blog-posts: Write blog articles ...\n"
    "</system-reminder>"
)


def test_the_standalone_transcript_reader_only_needs_the_hook_directory(tmp_path: Path) -> None:
    script = """import sys
sys.path.insert(0, sys.argv[1])
import skill_loader_input
assert sys.modules["hooks.scripts.skill_loader_input"] is skill_loader_input
print(skill_loader_input.strip_ambient_context("intent <command-name>extra</command-name>"))
"""
    hooks = Path(__file__).resolve().parents[1] / "hooks/scripts"
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script, str(hooks)], cwd=tmp_path, check=True, capture_output=True, text=True
    )
    assert result.stdout.strip() == "intent"


class TestStripAmbientContext:
    """The pure stripper drops harness wrappers, keeps real task text."""

    def test_drops_system_reminder_block(self) -> None:
        stripped = strip_ambient_context(f"fix the parser bug\n{_MEMORY_INDEX_AMBIENT}")
        assert "blog" not in stripped.lower()
        assert "fix the parser bug" in stripped

    def test_keeps_real_intent_text(self) -> None:
        stripped = strip_ambient_context(f"write a blog post about teatree\n{_MEMORY_INDEX_AMBIENT}")
        assert "write a blog post about teatree" in stripped

    def test_drops_unterminated_block(self) -> None:
        # A truncated injection (no closing tag) must not leak ambient text.
        stripped = strip_ambient_context("do the refactor <system-reminder>\nblog blog blog")
        assert "blog" not in stripped.lower()
        assert "do the refactor" in stripped

    def test_a_wrapper_cut_off_in_its_attributes_drops_the_remaining_context(self) -> None:
        assert strip_ambient_context("real task <system-reminder source=blog") == "real task"

    def test_a_closed_wrapper_keeps_the_next_request_before_an_unclosed_one(self) -> None:
        prompt = "first<COMMAND-ARGS key='x'>body</command-args>second<command-name>extra"
        assert strip_ambient_context(prompt) == "first second"

    def test_drops_command_wrappers(self) -> None:
        stripped = strip_ambient_context("real task <command-name>blog</command-name>")
        assert "blog" not in stripped.lower()
        assert "real task" in stripped


class TestInputLengthCap:
    """Only the bounded prefix of an owner message reaches the matcher."""

    def test_text_beyond_cap_is_not_processed(self) -> None:
        # A sentinel keyword placed strictly beyond the cap must never reach
        # the output — proving the function processes only the capped slice
        # (deterministic, not timing-dependent).
        sentinel = "ZZSENTINELZZ"
        filler = "x" * (_AMBIENT_STRIP_MAX_CHARS + 100)
        stripped = strip_ambient_context(f"real task {filler}{sentinel}")
        assert sentinel not in stripped

    def test_text_within_cap_survives(self) -> None:
        # A keyword just inside the cap is still processed normally.
        sentinel = "ZZSENTINELZZ"
        prefix = "y" * (_AMBIENT_STRIP_MAX_CHARS - len(sentinel) - 10)
        stripped = strip_ambient_context(f"{prefix}{sentinel}")
        assert sentinel in stripped

    def test_unterminated_open_tag_flood_stays_fast(self) -> None:
        import time

        flood = "<system-reminder> blog " * 9000
        assert len(flood) > 200_000
        start = time.process_time()
        assert strip_ambient_context(flood) == ""
        assert time.process_time() - start < 2.0
