"""FINAL BDD source declaration shared by test-plan writers and checkers."""

import json
import re
from collections.abc import Mapping
from typing import Final, Literal, NotRequired, TypedDict

from teatree.visibility import marker, marker_pattern

_FIELD = re.compile(
    r"^\s*(?:[-*]\s+)?\*\*(?:Scenario page|Scenario revision|Scenario status|Scenario IDs):\*\*",
    re.IGNORECASE | re.MULTILINE,
)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_SOURCE = re.compile(rf"<!--\s*{marker_pattern('bdd')}-source\b(?P<body>.*?)-->", re.DOTALL)
_TRACE = re.compile(rf"<!--\s*{marker_pattern('bdd')}-trace\b(?P<body>.*?)-->", re.DOTALL)
_LEGACY_TRACE = re.compile(r"<!--\s*covers?\s+(?P<body>.*?)\s*-->", re.IGNORECASE | re.DOTALL)
BDD_ID = re.compile(r"\bBDD-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*\b", re.IGNORECASE)

TICKET_SOURCE: Final = "ticket"

_BDD_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+.*\bbdd\b", re.IGNORECASE | re.MULTILINE)
_BDD_UNDERLINED_HEADING = re.compile(
    r"^ {0,3}(?![#>*+\-\s]|\d+[.)][ \t])[^\n]*\bbdd\b[^\n]*\n {0,3}(?:=+|-+)[ \t]*$", re.IGNORECASE | re.MULTILINE
)
_FENCED_CODE = re.compile(r"^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?^ {0,3}\1[ \t]*$", re.MULTILINE | re.DOTALL)
_SCENARIO_ID = re.compile(r"\bBDD-\d+-\d{3}\b")


class BddScenarioSource(TypedDict):
    kind: NotRequired[Literal["ticket"]]
    scenario_page: str
    scenario_revision: str
    status: str
    scenario_ids: list[str]


class BddSourceError(ValueError):
    def __init__(self, kind: Literal["bdd-source", "bdd-trace"], message: str) -> None:
        self.kind = kind
        super().__init__(message)

    @classmethod
    def missing_fields(cls, missing: list[str]) -> "BddSourceError":
        return cls("bdd-source", "scenario source is missing " + ", ".join(missing) + ".")

    @classmethod
    def not_final(cls, status: str) -> "BddSourceError":
        shown = status or "missing"
        return cls(
            "bdd-source",
            f"BDD status is {shown!r}; E2E work requires the ticket's FINAL BDD scenario set.",
        )

    @classmethod
    def ticket_source_not_allowed(cls) -> "BddSourceError":
        return cls(
            "bdd-source",
            "the ticket cannot be its own scenario source: its work item has a BDD section or could not be read, "
            "so the ticket's FINAL BDD scenario set is required.",
        )

    @classmethod
    def duplicate_ids(cls) -> "BddSourceError":
        return cls("bdd-source", "scenario source contains duplicate scenario IDs.")

    @classmethod
    def missing_declaration(cls) -> "BddSourceError":
        return cls(
            "bdd-source",
            f"scenario source is missing; add one hidden `<!-- {marker('bdd')}-source {{...}} -->` comment "
            "(manifest: `scenario_source`) carrying scenario_page, scenario_revision, status `final` and scenario_ids.",
        )

    @classmethod
    def malformed_declaration(cls) -> "BddSourceError":
        return cls(
            "bdd-source", f"test plan must carry exactly one hidden `<!-- {marker('bdd')}-source {{...}} -->` comment."
        )

    @classmethod
    def invalid_source_json(cls, error: json.JSONDecodeError) -> "BddSourceError":
        return cls("bdd-source", f"the `{marker('bdd')}-source` declaration is not valid JSON: {error}.")

    @classmethod
    def invalid_source_shape(cls) -> "BddSourceError":
        return cls(
            "bdd-source",
            f"the `{marker('bdd')}-source` declaration must be a JSON object with scenario_page, scenario_revision, "
            "status and scenario_ids.",
        )

    @classmethod
    def visible_declaration(cls) -> "BddSourceError":
        return cls(
            "bdd-source",
            "a scenario-source field (scenario page, revision, status, IDs) is visible to the "
            f"reader; the source lives only in the hidden `<!-- {marker('bdd')}-source {{...}} -->` comment.",
        )

    @classmethod
    def invalid_trace_json(cls, error: json.JSONDecodeError) -> "BddSourceError":
        return cls("bdd-trace", f"BDD trace is not valid JSON: {error}.")

    @classmethod
    def invalid_trace_shape(cls) -> "BddSourceError":
        return cls("bdd-trace", "BDD trace must be a JSON array of scenario IDs.")

    @classmethod
    def unknown_trace_ids(cls, unknown: list[str]) -> "BddSourceError":
        return cls(
            "bdd-trace",
            "test plan traces to scenario IDs outside the declared FINAL BDD set: " + ", ".join(unknown) + ".",
        )


def _validated_source(raw: Mapping[str, object]) -> BddScenarioSource:
    scenario_page = str(raw.get("scenario_page") or "").strip()
    revision = str(raw.get("scenario_revision") or "").strip()
    status = str(raw.get("status") or "").strip().lower()
    raw_ids = raw.get("scenario_ids")
    scenario_ids = [str(item).strip().strip("`") for item in raw_ids] if isinstance(raw_ids, list) else []
    scenario_ids = [item for item in scenario_ids if item]
    missing = [
        label
        for label, value in (
            ("scenario page", scenario_page),
            ("scenario revision", revision),
            ("scenario IDs", scenario_ids),
        )
        if not value
    ]
    if missing:
        raise BddSourceError.missing_fields(missing)
    if status != "final":
        raise BddSourceError.not_final(status)
    if len(scenario_ids) != len(set(scenario_ids)):
        raise BddSourceError.duplicate_ids()
    source: BddScenarioSource = {
        "scenario_page": scenario_page,
        "scenario_revision": revision,
        "status": status,
        "scenario_ids": scenario_ids,
    }
    if raw.get("kind") == TICKET_SOURCE:
        source["kind"] = TICKET_SOURCE
    return source


def parse_bdd_source_mapping(raw: object) -> BddScenarioSource:
    if not isinstance(raw, dict):
        raise BddSourceError.missing_declaration()
    return _validated_source({str(key): value for key, value in raw.items()})


def _declared_source(body: str) -> BddScenarioSource:
    declarations = [match.group("body") for match in _SOURCE.finditer(body)]
    if not declarations:
        raise BddSourceError.missing_declaration()
    if len(declarations) > 1:
        raise BddSourceError.malformed_declaration()
    try:
        raw = json.loads(declarations[0])
    except json.JSONDecodeError as error:
        raise BddSourceError.invalid_source_json(error) from None
    if not isinstance(raw, dict):
        raise BddSourceError.invalid_source_shape()
    return parse_bdd_source_mapping(raw)


def _traced_scenario_ids(body: str) -> set[str]:
    traced: set[str] = set()
    for match in _TRACE.finditer(body):
        try:
            raw = json.loads(match.group("body"))
        except json.JSONDecodeError as error:
            raise BddSourceError.invalid_trace_json(error) from None
        if not isinstance(raw, list) or not all(isinstance(item, str) and item.strip() for item in raw):
            raise BddSourceError.invalid_trace_shape()
        traced.update(item.strip() for item in raw)
    for match in _LEGACY_TRACE.finditer(body):
        traced.update(found.group(0) for found in BDD_ID.finditer(match.group("body")))
    return traced


def refuse_visible_bdd_source(body: str) -> None:
    if _FIELD.search(_HTML_COMMENT.sub("", body)):
        raise BddSourceError.visible_declaration()


def validate_bdd_source(body: str) -> BddScenarioSource:
    refuse_visible_bdd_source(body)
    source = _declared_source(body)
    unknown = sorted(_traced_scenario_ids(body) - set(source["scenario_ids"]))
    if unknown:
        raise BddSourceError.unknown_trace_ids(unknown)
    return source


def render_bdd_source(source: BddScenarioSource) -> str:
    declaration = json.dumps(_validated_source(source), separators=(",", ":"), sort_keys=True)
    return f"<!-- {marker('bdd')}-source {declaration} -->"


def coerce_bdd_source(raw: object) -> BddScenarioSource | None:
    if not isinstance(raw, dict):
        return None
    raw_ids = raw.get("scenario_ids")
    source: BddScenarioSource = {
        "scenario_page": str(raw.get("scenario_page") or ""),
        "scenario_revision": str(raw.get("scenario_revision") or ""),
        "status": str(raw.get("status") or ""),
        "scenario_ids": [str(item) for item in raw_ids] if isinstance(raw_ids, list) else [],
    }
    if raw.get("kind") == TICKET_SOURCE:
        source["kind"] = TICKET_SOURCE
    return source


def scenario_ids(text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_SCENARIO_ID.findall(_FENCED_CODE.sub("", text or ""))))


def has_bdd_section(work_item_description: str, scenarios_page: str = "") -> bool:
    text = _FENCED_CODE.sub("", work_item_description or "")
    return bool(_BDD_HEADING.search(text) or _BDD_UNDERLINED_HEADING.search(text) or scenario_ids(scenarios_page))


def ticket_scenario_source(
    *, issue_url: str, ticket_number: str, revision: str, scenario_count: int
) -> BddScenarioSource:
    return {
        "kind": TICKET_SOURCE,
        "scenario_page": issue_url,
        "scenario_revision": revision,
        "status": "final",
        "scenario_ids": [f"TICKET-{ticket_number}-{index:03d}" for index in range(1, max(scenario_count, 1) + 1)],
    }
