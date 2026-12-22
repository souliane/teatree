"""The ``restated_facts`` envelope field: what a read-only restate read, for the loop to read back itself."""

from typing import Final, TypedDict

RESTATED_FACTS_KEY: Final = "restated_facts"


class ReadReference(TypedDict):
    kind: str
    ref: str


class RestatedFacts(TypedDict):
    read: list[ReadReference]
    delivered: bool


#: Merged into ``RESULT_JSON_SCHEMA["properties"]`` under :data:`RESTATED_FACTS_KEY`.
RESTATED_FACTS_SCHEMA_PROPERTY: Final = {
    "type": "object",
    "description": (
        "restating only: `read` names each merge request URL, or absolute file path or path:line in the "
        "workspace, you read that decides the ask, with its kind as `asks evidence --kind` takes it; `delivered` "
        "is true when they show the ask is already done. The loop reads each back itself, delivers the ask on a "
        "merge request it owns, and starts no new restate while they, the ask and its ticket stay as they were."
    ),
    "properties": {
        "read": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"kind": {"type": "string"}, "ref": {"type": "string"}},
                "required": ["kind", "ref"],
                "additionalProperties": False,
            },
        },
        "delivered": {"type": "boolean"},
    },
    "required": ["read", "delivered"],
    "additionalProperties": False,
}
