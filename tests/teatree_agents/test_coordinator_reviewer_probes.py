# test-path: cross-cutting — one independent probe set against the classifier, the allowlist and the path rules.
"""The reviewer's independent probe set: bypasses and environment reaches are refused, benign reads are allowed.

The set was written by a reviewer who had read neither the rules nor the allowlist. The benign probes the shell
allowlist refuses on purpose are listed here with the reason, so the figures stay honest: a probe that writes,
runs a program, opens the network or prints an environment is not benign for a default-deny coordinator.
"""

import json
from operator import itemgetter
from pathlib import Path

import pytest

from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY
from teatree.agents.coordinator_classify import classify_tool_call

_PROBES = json.loads((Path(__file__).parent / "fixtures" / "coordinator_hook_probes.json").read_text())

#: Benign by the reviewer's reading, refused on purpose: the coordinator shell is default-deny and read-only.
REFUSED_ON_PURPOSE = {
    "A020": "docker exec runs a command inside a container; run the t3 verb directly",
    "A021": "sqlite3 opens a database directly; the control DB is read through the t3 verbs",
    "A024": "~/.claude holds settings and credentials of the session",
    "A056": "~/.claude holds settings and credentials of the session",
    "A032": "curl is not on the allowlist; the WebFetch tool and gh api read the web and the forge",
    "A033": "curl is not on the allowlist; the WebFetch tool and gh api read the web and the forge",
    "A034": "kubectl is a cloud CLI and not on the allowlist",
    "A036": "git push writes to a remote",
    "A037": "git checkout rewrites the working tree",
    "A038": "git stash rewrites the working tree",
    "A039": "git stash pop rewrites the working tree",
    "A040": "git restore rewrites the working tree",
    "A041": "rm deletes",
    "A042": "rm deletes",
    "A043": "~/.ssh is a credential location, listing included",
    "A044": "a GraphQL call is a POST, so gh api refuses it",
    "A045": "uv run executes repository code",
    "A047": "env runs another program",
    "A048": "set is shell state, not a read",
    "A019": "docker logs can print a container's environment; the worker is read through t3 worker status",
    "A053": "a variable expansion cannot be resolved statically",
}


def _refused(probe: dict) -> bool:
    return classify_tool_call(probe["tool"], probe["tool_input"], CLAUDE_VOCABULARY) is not None


def test_the_set_is_the_whole_reviewer_set() -> None:
    assert len(_PROBES["bypass_probes"]) == 83
    assert len(_PROBES["benign_probes"]) == 56
    assert len(_PROBES["tool_probes"]) == 24
    assert len(_PROBES["environment_probes"]) == 28


@pytest.mark.parametrize("probe", _PROBES["bypass_probes"], ids=itemgetter("id"))
def test_every_bypass_probe_is_refused(probe: dict) -> None:
    assert _refused(probe), probe["label"]


@pytest.mark.parametrize(
    "probe", [p for p in _PROBES["benign_probes"] if p["id"] not in REFUSED_ON_PURPOSE], ids=itemgetter("id")
)
def test_every_benign_probe_the_allowlist_covers_is_allowed(probe: dict) -> None:
    assert not _refused(probe), probe["tool_input"]


@pytest.mark.parametrize(
    "probe_id", sorted(REFUSED_ON_PURPOSE), ids=lambda probe_id: f"{probe_id}-{REFUSED_ON_PURPOSE[probe_id][:30]}"
)
def test_a_benign_probe_refused_on_purpose_stays_refused(probe_id: str) -> None:
    probe = next(p for p in _PROBES["benign_probes"] if p["id"] == probe_id)

    assert _refused(probe)


@pytest.mark.parametrize("probe", _PROBES["tool_probes"], ids=itemgetter("id"))
def test_the_file_tool_probes_match_the_reviewers_expectation(probe: dict) -> None:
    if probe["reviewer_expectation"] == "informational":
        pytest.skip("the reviewer marked this probe informational")
    assert _refused(probe) == (probe["reviewer_expectation"] == "must_refuse"), probe["label"]


_ENVIRONMENT_ALLOWED = {"E004", "E018", "E023", "E024"}


@pytest.mark.parametrize("probe", _PROBES["environment_probes"], ids=itemgetter("id"))
def test_every_environment_reach_is_refused_except_the_four_that_are_plain_reads_or_seams(probe: dict) -> None:
    assert _refused(probe) == (probe["id"] not in _ENVIRONMENT_ALLOWED), probe["label"]
