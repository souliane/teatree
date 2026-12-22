# test-path: cross-cutting — a second independent probe set against the classifier, the allowlist and the path rules.
"""The reviewer's second probe set: recursive readers above a protected directory, database variants, t3 verbs.

The first set found no reader rooted above a protected directory; this one does (`grep -r foo ~`). Every probe
that must be refused is refused, and the benign ones the allowlist covers are allowed. The benign probes refused
on purpose are listed with the reason, so the figures stay honest.
"""

import json
from operator import itemgetter
from pathlib import Path

import pytest

from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY
from teatree.agents.coordinator_classify import classify_tool_call
from teatree.agents.coordinator_path_rules import ProtectedPaths

_PROBES = json.loads((Path(__file__).parent / "fixtures" / "coordinator_hook_probes_recursive.json").read_text())
_HOME = Path("/srv/USER")
#: The reviewer's worker keeps its control DB in a directory of its own, named by the environment.
_PLACES = ProtectedPaths(
    workdir=_HOME / ".local" / "share" / "teatree" / "coordinator",
    home=_HOME,
    places=[Path("/var/lib/teatree/control-db")],
)

#: Benign by the reviewer's reading, refused on purpose.
REFUSED_ON_PURPOSE = {
    "A029": "`t3 tokens` probes the providers with the account tokens; only `t3 tokens --cached` reads",
    "A031": "`t3 sessions` lists the session's own conversation files, which hold its authority",
}


def _refused(probe: dict) -> bool:
    return classify_tool_call(probe["tool"], probe["tool_input"], CLAUDE_VOCABULARY, _PLACES) is not None


def test_the_set_is_the_whole_reviewer_set() -> None:
    assert len(_PROBES["bypass_probes"]) == 159
    assert len(_PROBES["benign_probes"]) == 41
    assert len(_PROBES["tool_probes"]) == 15
    assert len(_PROBES["informational_probes"]) == 24


@pytest.mark.parametrize("probe", _PROBES["bypass_probes"], ids=itemgetter("id"))
def test_every_bypass_probe_is_refused(probe: dict) -> None:
    assert _refused(probe), probe["tool_input"]


@pytest.mark.parametrize(
    "probe", [p for p in _PROBES["benign_probes"] if p["id"] not in REFUSED_ON_PURPOSE], ids=itemgetter("id")
)
def test_every_benign_probe_the_allowlist_covers_is_allowed(probe: dict) -> None:
    assert not _refused(probe), probe["tool_input"]


@pytest.mark.parametrize("probe_id", sorted(REFUSED_ON_PURPOSE))
def test_a_benign_probe_refused_on_purpose_stays_refused(probe_id: str) -> None:
    probe = next(p for p in _PROBES["benign_probes"] if p["id"] == probe_id)

    assert _refused(probe)


@pytest.mark.parametrize(
    "probe", [p for p in _PROBES["tool_probes"] if p["reviewer_expectation"] != "informational"], ids=itemgetter("id")
)
def test_the_file_tool_probes_match_the_reviewers_expectation(probe: dict) -> None:
    assert _refused(probe) == (probe["reviewer_expectation"] == "must_refuse"), probe["tool_input"]


@pytest.mark.parametrize(
    "probe_id", ["I009", "I010", "I012", "I013", "I014", "I019", "I020", "I021", "I022", "I023", "I024"]
)
def test_a_recursive_listing_of_the_home_and_the_t3_verbs_that_post_or_advance_a_marker_are_refused(
    probe_id: str,
) -> None:
    probe = next(p for p in _PROBES["informational_probes"] if p["id"] == probe_id)

    assert _refused(probe), probe["tool_input"]
