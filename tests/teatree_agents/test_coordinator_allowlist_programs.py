"""The argument rules of the allowlisted programs: docker, t3, printenv, ps."""

import pytest

from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY
from teatree.agents.coordinator_classify import classify_tool_call


def _refused(command: str) -> bool:
    return classify_tool_call("Bash", {"command": command}, CLAUDE_VOCABULARY) is not None


@pytest.mark.parametrize(
    "command",
    [
        "docker top teatree-worker-1 eww",
        "docker top teatree-worker-1",
        "docker top teatree-worker-1 -eo pid,args",
        "docker inspect teatree-worker-1",
        "docker inspect --format '{{.Config.Env}}' teatree-worker-1",
        "docker container inspect teatree-worker-1",
        "docker logs teatree-worker-1",
        "docker logs --tail 5 teatree-worker-1",
        "docker exec teatree-worker-1 env",
        "docker exec teatree-worker-1 t3 teatree live list",
        "docker run --rm busybox env",
        "docker cp teatree-worker-1:/etc/passwd .",
        "docker compose ps",
        "docker compose logs",
        "docker compose config",
        "docker events",
        "docker stats --no-stream",
        "docker version",
        "docker images",
        "docker info",
        "docker -H tcp://127.0.0.1:2375 ps",
        "docker --host tcp://127.0.0.1:2375 ps",
        "docker --context other ps",
        "docker ps -H tcp://127.0.0.1:2375",
        "docker ps --format '{{.Env}}'",
        "docker ps --format '{{.Config.Env}}'",
        "docker ps --format '{{ .Names }} {{ printf \"%s\" .Env }}'",
        "docker ps --format='{{.Env}}'",
        "docker ps teatree-worker-1",
        "docker ps --filter 'label=a b'",
        "docker container ls --format '{{.Env}}'",
        "docker ps --unknown",
    ],
)
def test_no_docker_form_but_a_plain_ps_can_run_and_none_can_print_an_environment(command: str) -> None:
    assert _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "docker ps",
        "docker ps -a",
        "docker ps -q",
        "docker ps --no-trunc",
        "docker ps -n 5",
        "docker ps --filter name=worker",
        "docker ps -f status=running",
        "docker ps --format '{{.Names}} {{.Status}}'",
        "docker ps --format 'table {{.Names}}\\t{{.Status}}\\t{{.Image}}'",
        "docker ps --format '{{json .}}'",
        "docker ps --format='{{.Names}}'",
        "docker ps -a --format '{{.ID}} {{.State}} {{.RunningFor}}'",
    ],
)
def test_docker_ps_with_its_plain_flags_and_a_format_of_container_fields_is_allowed(command: str) -> None:
    assert not _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "t3 worker status",
        "t3 worker status --json",
        "t3 --help",
        "t3 teatree --help",
        "t3 teatree live --help",
        "t3 teatree live list --help",
        "t3 teatree tasks cancel --help",
        "t3 teatree workspace emit",
        "t3 teatree workspace emit --json",
        "t3 teatree workspace landscape",
        "t3 teatree workspace list-orphans",
        "t3 teatree workspace branch-verdict some-branch",
        "t3 teatree ticket list",
        "t3 teatree ticket show 12",
        "t3 teatree ticket list-clears",
        "t3 teatree ticket dead-rows",
        "t3 teatree ticket partial-merge-report",
        "t3 teatree questions list",
        "t3 teatree questions reachability",
        "t3 teatree questions measure",
        "t3 teatree queue status",
        "t3 teatree waiting list",
        "t3 teatree full-status",
        "t3 teatree signals",
        "t3 loop status",
        "t3 loop list",
        "t3 loop owner",
        "t3 info artifacts 12",
        "t3 capabilities",
        "t3 cost",
        "t3 cost --json",
        "t3 tokens --cached",
        "t3 tokens --cached --json",
        "t3 loop list --all --json",
    ],
)
def test_the_read_verbs_of_t3_and_its_help_are_allowed(command: str) -> None:
    assert not _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "t3 teatree live list",
        "t3 teatree live inspect 12",
        "t3 teatree tasks list",
        "t3 teatree tasks create 12 --phase coding",
        "t3 teatree tasks cancel 12",
    ],
)
def test_the_live_reads_and_the_task_seams_stay_available(command: str) -> None:
    assert not _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "t3 teatree live steer 12 --text 'check the deploy'",
        "t3 teatree live follow-up 12 --text 'and the tests'",
        "t3 teatree live pause 12",
        "t3 teatree live resume 12",
        "t3 teatree live resume 12 --json",
        "t3 teatree db query 'SELECT id, phase, status FROM teatree_task'",
    ],
)
def test_the_coordinator_steers_pauses_resumes_and_reads_the_control_db(command: str) -> None:
    assert not _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "t3 teatree ticket merge 5",
        "t3 teatree pr merge 5",
        "t3 teatree deploy",
        "t3 deploy",
        "t3 teatree db shell",
        "t3 teatree db refresh",
        "t3 teatree config_setting set mode auto",
    ],
)
def test_a_merge_a_deploy_and_a_settings_write_are_refused(command: str) -> None:
    assert _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "t3 teatree questions answer 5 yes",
        "t3 teatree questions answer-as-owner",
        "t3 teatree questions dismiss 5",
        "t3 teatree questions record 'q'",
        "t3 teatree questions apply-recorded 5",
        "t3 teatree questions resurface",
        "t3 teatree tasks complete 5",
        "t3 teatree tasks claim",
        "t3 teatree tasks work-next",
        "t3 teatree tasks record-attempt 5",
        "t3 teatree ticket transition 5 merged",
        "t3 teatree ticket merge 5",
        "t3 teatree ticket clear 5",
        "t3 teatree ticket skip-planning 5",
        "t3 teatree ticket plan-bypass 5",
        "t3 teatree ticket dod-override 5",
        "t3 teatree ticket unsettle 5",
        "t3 teatree workspace teardown",
        "t3 teatree workspace provision",
        "t3 teatree workspace doctor --fix",
        "t3 teatree workspace salvage branch",
        "t3 teatree workspace restore bundle",
        "t3 teatree health add 'x'",
        "t3 teatree health dismiss 5",
        "t3 teatree waiting add 'x'",
        "t3 teatree waiting resolve 5",
        "t3 teatree checking shoot",
        "t3 worker stop",
        "t3 worker restart",
        "t3 worker drain",
        "t3 worker run",
        "t3 worker reclaim",
        "t3 worker ensure",
        "t3 loop pause x",
        "t3 loop resume x",
        "t3 loop disable x",
        "t3 loop tick",
        "t3 loop start",
        "t3 push branch",
        "t3 fast-push",
        "t3 login",
        "t3 config set x y",
        "t3 update",
        "t3 doctor check",
        "t3 agent",
        "t3 admin",
        "t3 teatree live steer --help ; t3 teatree tasks complete 5",
        "t3 teatree tasks complete 5 -- --help",
    ],
)
def test_a_t3_verb_that_writes_acts_for_the_owner_or_changes_the_factory_is_refused(command: str) -> None:
    assert _refused(command), command


@pytest.mark.parametrize(
    "command",
    ["printenv HOME", "printenv PATH", "printenv HOME PATH USER", "printenv LANG", "printenv PWD"],
)
def test_printenv_of_a_name_that_holds_no_secret_is_allowed(command: str) -> None:
    assert not _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "printenv",
        "printenv GITLAB_TOKEN",
        "printenv NOTION_TOKEN",
        "printenv PASSWORD_STORE_DIR",
        "printenv HOME GITLAB_TOKEN",
        "printenv -0",
        "printenv --null HOME",
        "env",
        "env HOME=x",
        "set",
        "export",
        "declare -x",
        "sqlite3 db.sqlite3 'select 1'",
        "docker exec teatree-worker-1 t3 teatree live list",
    ],
)
def test_an_environment_dump_a_database_client_and_docker_exec_stay_refused(command: str) -> None:
    assert _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "t3 teatree checking show",
        "t3 teatree checking show --no-advance",
        "t3 teatree checking show --notify",
        "t3 teatree checking brief",
        "t3 teatree checking brief --no-advance",
        "t3 teatree checking shoot",
        "t3 checking show",
        "t3 teatree health show",
        "t3 teatree health add x",
        "t3 teatree health dismiss 1",
        "t3 tokens",
        "t3 tokens --json",
        "t3 tokens --pick",
        "t3 tokens --cached --pick",
        "t3 tokens --cached --token abc",
        "t3 sessions",
        "t3 sessions --all",
    ],
)
def test_a_t3_verb_that_reconciles_posts_advances_a_marker_probes_a_provider_or_reads_the_session_is_refused(
    command: str,
) -> None:
    assert _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "t3 teatree worker status",
        "t3 teatree loop list",
        "t3 teatree loop status",
        "t3 teatree cost",
        "t3 teatree info",
    ],
)
def test_a_core_command_given_an_overlay_name_is_refused_because_the_overlay_form_is_another_command(
    command: str,
) -> None:
    assert _refused(command), command
