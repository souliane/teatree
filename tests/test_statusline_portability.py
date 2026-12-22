# test-path: cross-cutting — pins the three laptop-side scripts against bash 4+ and GNU-only constructs.
"""A colleague's laptop may have only bash 3.2 and BSD tools, so these scripts may use neither bash 4+ nor GNU-only flags."""

import re
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "hooks" / "scripts"
LAPTOP_SCRIPTS = ("statusline_factory.sh", "statusline_setup.sh", "mcp_sign_in_header.sh")

NOT_IN_BASH_3 = {
    "declare -A": r"\bdeclare\s+-A\b",
    "mapfile": r"\bmapfile\b",
    "readarray": r"\breadarray\b",
    "${x,,}": r"\$\{[A-Za-z_]\w*,,",
    "${x^^}": r"\$\{[A-Za-z_]\w*\^\^",
    "|&": r"\|&",
    ";&": r";;?&",
    "coproc": r"\bcoproc\b",
    "local -n": r"\blocal\s+-n\b",
    "EPOCHSECONDS": r"\bEPOCH(SECONDS|REALTIME)\b",
    "printf %(": r"printf\s+[^\n]*%\(",
}
GNU_ONLY = {
    "date -d": r"\bdate\s+(-\S+\s+)*-d\b",
    "stat -c": r"\bstat\s+(-\S+\s+)*-c\b",
    "readlink -f": r"\breadlink\s+(-\S+\s+)*-f\b",
    "sed -i": r"\bsed\s+(-\S+\s+)*-i\b",
    "grep -P": r"\bgrep\s+(-\S+\s+)*-\w*P",
    "timeout": r"(^|[;&|(]|\s)timeout\s",
}
BANNED = {**NOT_IN_BASH_3, **GNU_ONLY}
EXAMPLES = {
    "declare -A": "declare -A map",
    "mapfile": "mapfile -t lines < file",
    "readarray": "readarray lines < file",
    "${x,,}": 'lower="${name,,}"',
    "${x^^}": 'upper="${name^^}"',
    "|&": "cmd |& tee log",
    ";&": "case $x in a) echo a ;& b) echo b ;; esac",
    "coproc": "coproc worker { sleep 1; }",
    "local -n": "local -n ref=other",
    "EPOCHSECONDS": 'now="$EPOCHSECONDS"',
    "printf %(": "printf '%(%s)T' -1",
    "date -d": 'date -d "@$epoch" +%H:%M',
    "stat -c": "stat -c %Y file",
    "readlink -f": 'readlink -f "$0"',
    "sed -i": "sed -i 's/a/b/' file",
    "grep -P": "grep -P '\\d+' file",
    "timeout": "timeout 5 curl url",
}


def _code_lines(script: str) -> list[str]:
    text = (SCRIPTS / script).read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def _found(lines: list[str]) -> list[str]:
    return sorted({name for line in lines for name, pattern in BANNED.items() if re.search(pattern, line)})


@pytest.mark.parametrize("script", LAPTOP_SCRIPTS)
def test_a_laptop_script_uses_no_bash_4_construct_and_no_gnu_only_flag(script: str) -> None:
    lines = _code_lines(script)

    assert lines
    assert _found(lines) == []


@pytest.mark.parametrize("construct", sorted(BANNED))
def test_the_scan_flags_each_banned_construct_it_names(construct: str) -> None:
    assert _found([EXAMPLES[construct]]) == [construct]
