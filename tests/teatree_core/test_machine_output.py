import dataclasses
import datetime
import enum
import io
import json

import pytest
from django.core.management import call_command
from django.test import TestCase
from django_typer.management import TyperCommand, command

from teatree.core.machine_output import MachineOutputCommand, call_command_streamed, emit, last_json_object, to_jsonable


class _Color(enum.Enum):
    RED = "red"
    RANK = 3


@dataclasses.dataclass
class _Row:
    name: str
    color: _Color
    when: datetime.date


class TestToJsonable:
    def test_scalars_pass_through(self) -> None:
        yes = True
        assert to_jsonable(1) == 1
        assert to_jsonable("x") == "x"
        assert to_jsonable(yes) is True
        assert to_jsonable(None) is None

    def test_enum_uses_value(self) -> None:
        assert to_jsonable(_Color.RED) == "red"
        assert to_jsonable(_Color.RANK) == 3

    def test_datetime_isoformat(self) -> None:
        assert to_jsonable(datetime.date(2026, 7, 4)) == "2026-07-04"

    def test_dataclass_recurses_into_enum_and_date(self) -> None:
        row = _Row(name="a", color=_Color.RED, when=datetime.date(2026, 1, 2))
        assert to_jsonable(row) == {"name": "a", "color": "red", "when": "2026-01-02"}

    def test_nested_list_of_dataclasses_is_json_dumpable(self) -> None:
        rows = [_Row("a", _Color.RED, datetime.date(2026, 1, 2))]
        # Round-trips through json.dumps without raising.
        assert json.loads(json.dumps(to_jsonable(rows))) == [{"name": "a", "color": "red", "when": "2026-01-02"}]

    def test_unknown_leaf_degrades_to_str(self) -> None:
        assert to_jsonable(object()) is not None  # str(object) — no raise


class TestLastJsonObject:
    def test_skips_noise_and_returns_the_last_object(self) -> None:
        text = '{"action": "draft"}\nprose\n{"action": "post"}\ntrailing prose\n{unclosed\n{bad json}'
        assert last_json_object(text) == {"action": "post"}

    def test_returns_none_without_a_json_object(self) -> None:
        assert last_json_object("just prose\nmore prose") is None


class TestEmit:
    def test_json_writes_pure_json_to_stdout_nothing_to_stderr(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        emit({"a": 1, "b": True}, json_output=True, out=out, err=err, human="human noise")
        assert json.loads(out.getvalue()) == {"a": 1, "b": True}
        assert err.getvalue() == ""

    def test_non_json_writes_human_to_stderr_nothing_to_stdout(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        emit({"a": 1}, json_output=False, out=out, err=err, human="the human view\n")
        assert out.getvalue() == ""
        assert err.getvalue() == "the human view\n"

    def test_non_json_callable_human_renders_to_stderr(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        emit(
            [1, 2],
            json_output=False,
            out=out,
            err=err,
            human=lambda s: s.write("rendered table"),
        )
        assert out.getvalue() == ""
        assert err.getvalue() == "rendered table"

    def test_non_json_without_human_emits_nothing(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        emit({"a": 1}, json_output=False, out=out, err=err)
        assert out.getvalue() == ""
        assert err.getvalue() == ""


class TestMachineOutputCommandPinsPrintResult(TestCase):
    """``print_result = False`` must survive ``call_command(..., stdout=...)``.

    ``BaseCommand.execute`` swaps in Django's own ``OutputWrapper`` for a passed
    stream, and that wrapper has no ``disable`` flag — so without the base the pin
    is a silent no-op and the typed return lands on stdout after ``emit`` already
    wrote the JSON there.
    """

    @staticmethod
    def _channels(*args: str, **kwargs: object) -> tuple[str, str]:
        out, err = io.StringIO(), io.StringIO()
        call_command("signals", *args, stdout=out, stderr=err, **kwargs)
        return out.getvalue(), err.getvalue()

    def test_command_subclasses_the_seam_base(self) -> None:
        from teatree.core.management.commands.signals import Command

        assert issubclass(Command, MachineOutputCommand)

    def test_json_stdout_carries_exactly_one_document(self) -> None:
        out, err = self._channels("--json")
        assert json.loads(out)
        assert err == ""

    def test_human_mode_writes_nothing_to_stdout(self) -> None:
        out, err = self._channels()
        assert out == ""
        assert err != ""


class _NonStrReturn(TyperCommand):
    """A command whose typed return Django's own ``OutputWrapper`` cannot print."""

    @command()
    def pk(self) -> int:
        self.stdout.write("body line")
        return 1091

    @command()
    def other(self) -> str:
        return "x"

    @command()
    def split(self, shout: bool = False) -> int:
        self.stdout.write("on stdout")
        self.stderr.write("LOUD" if shout else "on stderr")
        return 7


class TestCallCommandStreamed(TestCase):
    """Capturing a child command's output must not hand Django the option that breaks it.

    ``BaseCommand.execute`` swaps django-typer's str-casting wrapper for Django's own
    whenever ``stdout=``/``stderr=`` is passed, and Django's then calls ``.endswith`` on
    the raw return — so a truthy non-``str`` return crashes the CALLER mid-walk.
    """

    def test_the_control_shape_still_raises(self) -> None:
        buf = io.StringIO()
        with pytest.raises(AttributeError, match="endswith"):
            call_command(_NonStrReturn(), "pk", stdout=buf, stderr=buf)

    def test_streamed_call_returns_the_typed_value_and_captures_stdout(self) -> None:
        buf = io.StringIO()
        assert call_command_streamed(_NonStrReturn(), "pk", stream=buf) == 1091
        assert "body line" in buf.getvalue()

    def test_streamed_call_keeps_stderr_on_its_own_stream_and_forwards_options(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        assert call_command_streamed(_NonStrReturn(), "split", stream=out, stderr=err, shout=True) == 7
        assert "on stdout" in out.getvalue()
        assert err.getvalue().strip() == "LOUD"

    def test_streamed_call_resolves_a_registered_command_by_name(self) -> None:
        buf = io.StringIO()
        call_command_streamed("signals", stream=buf)
        assert buf.getvalue() != ""
