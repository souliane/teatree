from dataclasses import dataclass
from pathlib import Path

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException


@dataclass(frozen=True, slots=True)
class JUnitCase:
    failures: tuple[str, ...]
    errors: tuple[str, ...]
    skipped: bool

    @property
    def passed(self) -> bool:
        return not (self.failures or self.errors or self.skipped)


def read_junit_cases(report: Path) -> list[JUnitCase]:
    try:
        root = ElementTree.parse(report).getroot()
    except (OSError, ElementTree.ParseError, DefusedXmlException):
        return []
    return [
        JUnitCase(
            failures=tuple(result.get("message", "") for result in case.iterfind("failure")),
            errors=tuple(result.get("message", "") for result in case.iterfind("error")),
            skipped=case.find("skipped") is not None,
        )
        for case in root.iter("testcase")
    ]
