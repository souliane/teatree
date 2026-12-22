"""Read a setting's text as one member of its enum, refusing anything else by the setting's name."""

from enum import StrEnum


def parse_member[E: StrEnum](enum: type[E], value: str, setting: str) -> E:
    try:
        return enum(value.strip().lower())
    except ValueError as exc:
        valid = ", ".join(member.value for member in enum)
        msg = f"Invalid {setting} {value!r}; valid values: {valid}"
        raise ValueError(msg) from exc


__all__ = ["parse_member"]
