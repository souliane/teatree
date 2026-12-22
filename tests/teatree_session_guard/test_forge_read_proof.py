import pytest

from teatree.session_guard.command_inventory import ActionKind
from teatree.session_guard.session_actions import Ownership, gated_action

OWNERSHIP = Ownership(branches={"own"}, current_branch=lambda _cwd: "own", exported=frozenset())
FORGE_GATED = {
    "graphql_variable": "gh api graphql -f 'query=$Q'",
    "graphql_substitution": "gh api graphql -f 'query=$(cat q)'",
    "graphql_file": "gh api graphql -F query=@q",
    "graphql_commented_mutation": "glab api graphql --raw-field 'query=# query\nmutation { write }'",
    "graphql_missing": "gh api graphql",
    "graphql_other_operation": "gh api graphql -f 'query=subscription { events { id } }'",
    "graphql_named_post": "gh api graphql -X POST -f 'query=query { viewer { login } }'",
    "api_unknown_method": "gh api -X OPTIONS repos/o/r/pulls/5/merge",
    "api_lowercase_write": "glab api --method=options projects/o%2Fr/merge_requests/5/merge",
    "pager_assignment": "PAGER='glab mr merge 5' glab mr view 5",
    "glab_pager_assignment": "GLAB_PAGER='glab mr merge 5' glab mr view 5",
    "git_pager_assignment": "GIT_PAGER='glab mr merge 5' git log",
    "exported_pager": "export GIT_PAGER='glab mr merge 5'; git log",
    "env_pager": "env GIT_PAGER='glab mr merge 5' git log",
    "lessopen": "LESSOPEN='|glab mr merge 5 %s' git log",
    "non_screened_program": "EDITOR='glab mr merge 5' less file",
    "absolute_pager": "PAGER='/usr/bin/glab mr merge 5' glab mr view 5",
    "pager_wrapper": "PAGER='xargs glab mr merge 5' glab mr view 5",
    "pager_shell": "bash -c \"PAGER='glab mr merge 5' git log\"",
    "assigned_private_post": "PAGER='glab mr note 5 -R example-group/a -m hi' glab mr view 5",
}


@pytest.mark.parametrize("command", FORGE_GATED.values(), ids=FORGE_GATED)
def test_forge_unproven_reads_and_assigned_commands_are_gated(command: str) -> None:
    action = gated_action("Bash", {"command": command}, OWNERSHIP)
    assert action is not None
    assert action.kind is (ActionKind.PUBLIC_POST if "graphql" in command or "mr note" in command else ActionKind.MERGE)


@pytest.mark.parametrize(
    "command",
    [
        "gh api graphql -f 'query=query { viewer { login } }'",
        "glab api graphql -f 'query=# comment\nquery { currentUser { name } }'",
        "gh api graphql -f 'query={ viewer { login } }'",
        "PAGER=cat glab mr view 5",
    ],
)
def test_literal_queries_and_inert_pager_stay_ungated(command: str) -> None:
    assert gated_action("Bash", {"command": command}, OWNERSHIP) is None
