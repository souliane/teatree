import pytest

from teatree.agents.coordinator_credential_reads import is_credential_read, part_writes_nothing, writes_nothing


@pytest.mark.parametrize(
    "command",
    [
        "cat 'unclosed",
        "sqlite3 -cmd 'DELETE FROM t' db.sqlite3 'SELECT 1'",
        "sqlite3 db.sqlite3",
        "sqlite3 db.sqlite3 ';'",
        "sqlite3 db.sqlite3 .output /tmp/copy",
        'psql "$FACTORY_CONTROL_DB_URL" -c "UPDATE core_task SET phase = 1"',
        'psql "$FACTORY_CONTROL_DB_URL" -c "SELECT 1; DROP TABLE core_task"',
        'psql "$FACTORY_CONTROL_DB_URL" -c "SELECT * INTO copy FROM core_task"',
        'psql "$FACTORY_CONTROL_DB_URL" -c "SELECT nextval(\'core_task_id_seq\')"',
        'psql "$FACTORY_CONTROL_DB_URL" -c "SELECT pg_read_file(\'/etc/passwd\')"',
        'psql "$FACTORY_CONTROL_DB_URL" -c "SELECT lo_export(1, \'/tmp/copy\')"',
        'psql "$FACTORY_CONTROL_DB_URL" -c "SELECT id FROM core_task FOR UPDATE"',
        'psql "$FACTORY_CONTROL_DB_URL" -c "COPY core_task TO \'/tmp/copy\'"',
        'psql "$FACTORY_CONTROL_DB_URL" -f /tmp/script.sql',
        'psql "$FACTORY_CONTROL_DB_URL" -o /tmp/copy -c "SELECT 1"',
        'psql "$FACTORY_CONTROL_DB_URL" -c',
        'psql "$FACTORY_CONTROL_DB_URL"',
        "cat ~/.netrc &",
        "(cat ~/.netrc)",
        "TOKEN=x cat ~/.netrc",
        "",
        "cat ~/.netrc > /tmp/copy",
        "sort -o /tmp/copy ~/.netrc",
        "sort -o/tmp/copy ~/.netrc",
        "sort --out=/tmp/copy ~/.netrc",
        "sort --output=/tmp/copy ~/.netrc",
        "sort --compress-program=sh ~/.netrc",
        "sort -T /tmp ~/.netrc",
        "base64 --output=/tmp/copy ~/.netrc",
        "base64 -o /tmp/copy ~/.netrc",
        "xxd ~/.ssh/id_rsa /tmp/copy",
        "xxd -r dump ~/.ssh/id_rsa",
        "less ~/.netrc",
        "more ~/.netrc",
        "sed -n '1,4p' ~/.netrc",
        "sed --sandbox -n '1,4p' ~/.netrc",
        "sed 's/a/b/w /tmp/copy' ~/.netrc",
        "awk '{print > \"/tmp/copy\"}' ~/.netrc",
        "tar -cf /tmp/copy.tar ~/.ssh",
        "find ~/.ssh -name id_rsa -delete",
        "find ~/.ssh -fprint /tmp/list",
        "find ~/.ssh -name id_rsa -exec cat {} +",
        "find ~/.ssh -exec cp {} /tmp/ ;",
        "xargs cat < ~/.netrc",
        "xargs -I {} cp {} /tmp/ < ~/.netrc",
        "xargs -n1 -P8 cat < ~/.netrc",
        "git -C repo show HEAD:tests/fixtures/server.key",
        "git -c core.pager=sh show HEAD:.npmrc",
        "git --config-env=core.pager=PAGER show HEAD:.npmrc",
        "git diff --ext-diff HEAD -- .npmrc",
        "git log --textconv -p -- .npmrc",
        "git diff --output=/tmp/copy HEAD -- .npmrc",
        "git grep -O token",
        "grep --exclude-from=list token ~/.netrc",
        "head --bytes=1 --follow ~/.netrc",
        "tail -f ~/.netrc",
        "glab auth login",
        "python3 -c 'print(open(\".npmrc\").read())'",
        "cat ~/.netrc # read it\nrm -rf ~/work",
    ],
)
def test_a_command_that_is_not_a_plain_read_is_not_served(command: str) -> None:
    assert not is_credential_read(command)


def test_a_plain_read_joined_by_pipes_and_sequencing_is_served() -> None:
    assert is_credential_read("pass show forge/token | head -1; gh auth status && tail -n 2 ~/.netrc")


@pytest.mark.parametrize(
    "command",
    [
        "jq -r '.diff' saved/tool-results/diff.json",
        "jq --arg key token -r '.[$key]' saved/tool-results/diff.json",
        "wc -l .npmrc",
        "cat .npmrc | base64",
        "cat < ~/.netrc",
        "sort -t= -k1 .npmrc | cut -d= -f1",
        "grep -rn --color=never -e token -- tests/fixtures",
        "grep --color token .npmrc",
        "head -20 .npmrc",
        "tail -n 5 .npmrc",
        "find ~/.ssh -name id_rsa -type f",
        "glab auth status",
        "diff -u .env.example .env.test",
        "xxd -l 64 tests/fixtures/server.key",
        "sha256sum tests/fixtures/server.key",
    ],
)
def test_a_read_in_a_read_only_program_with_its_known_options_is_served(command: str) -> None:
    assert is_credential_read(command)


@pytest.mark.parametrize(
    "command",
    [
        'psql "$FACTORY_CONTROL_DB_URL" -At -c "SELECT count(*) FROM core_task"',
        'psql "$FACTORY_CONTROL_DB_URL" --csv --command="select key from teatree_config_setting"',
    ],
)
def test_a_select_only_psql_query_with_format_flags_is_served(command: str) -> None:
    assert is_credential_read(command)


@pytest.mark.parametrize(
    "command",
    [
        "git -C repo show HEAD:tests/fixtures/server.key",
        "git -C repo diff --stat origin/main...HEAD -- .npmrc",
        "git log --oneline -n 5 -- .npmrc | head -3",
        "git ls-files -z",
    ],
)
def test_a_git_read_with_its_known_options_writes_nothing(command: str) -> None:
    assert writes_nothing(command)


@pytest.mark.parametrize(
    "command",
    [
        "git diff --out=/tmp/copy HEAD -- .npmrc",
        "git diff --output=/tmp/copy HEAD -- .npmrc",
        "git diff --ext-diff HEAD -- .npmrc",
        "git log --textconv -p -- .npmrc",
        "git -c core.pager=sh show HEAD:.npmrc",
        "git --config-env=core.pager=PAGER show HEAD:.npmrc",
        "git grep -O token",
        "git --git-dir=/tmp/other.git log",
        "git checkout -- .npmrc",
    ],
)
def test_a_git_call_with_an_unknown_or_abbreviated_option_is_not_a_read(command: str) -> None:
    assert not writes_nothing(command)


@pytest.mark.parametrize(
    ("argv", "writes"),
    [
        (("cd", "/srv/repo"), False),
        (("cat", "README.md"), False),
        (("git", "log", "--oneline"), False),
        (("mv", "hooks", "hooks.off"), True),
        (("cp", "/tmp/c", "config"), True),
    ],
)
def test_each_part_is_read_for_whether_it_changes_a_file(argv: tuple[str, ...], *, writes: bool) -> None:
    assert part_writes_nothing(argv) is not writes


def test_moving_into_a_directory_before_a_read_changes_no_file() -> None:
    assert writes_nothing("cd /srv/repo && cat README.md")


def test_read_proof_checks_the_command_on_the_next_line() -> None:
    assert not writes_nothing("cat sample # comment\nmkdir output")
    assert not is_credential_read("cat sample # comment\nmkdir output")


def test_a_newline_inside_a_quoted_query_stays_in_its_argument() -> None:
    assert is_credential_read("sqlite3 sample 'select\n1'")
