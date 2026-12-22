"""``redact_secrets`` must cover every credential-carrying word shape, not just headers and queries.

A failing command's argv is echoed verbatim into the transcript by
:class:`CommandFailedError`, so whatever this function misses is published. It
covers an ``Authorization:`` header, a ``?token=`` query parameter and a
``NAME=value`` assignment (a ``docker run -e`` forward, an env prefix on a command).

The name test is by SUFFIX CLASS — ``KEY`` / ``SECRET`` / ``PASSWORD`` / ``TOKEN``
— because a per-variable list is a list someone forgets to extend.
"""

import time
from collections.abc import Callable

import pytest

from teatree.utils.command_redaction import (
    REDACTED,
    carries_secret,
    looks_like_secret,
    scrub,
    shown_address,
    shows_credential,
)
from teatree.utils.run import redact_secrets

CHAIN_UNITS = 2_000
CHAIN_GROWTH = 4
# Linear cost grows about 4x for a 4x longer input, quadratic about 16x.
MAX_COST_GROWTH = 10
TIMING_REPEATS = 5
CREDENTIAL_RUN_CHARACTERS = 400_000
NAME_RUN = "deploy-" * 40
CREDENTIAL_WORDS = (
    "password",
    "token",
    "credential",
    "passwd",
    "private_key",
    "access_key",
    "private-key",
    "access-key",
)
READ_BUDGET_SECONDS = 1.0


class TestEnvAssignmentsAreRedacted:
    @pytest.mark.parametrize(
        "arg",
        [
            "ANTHROPIC_API_KEY=sk-" + "ant-notarealvalue",
            "FACTORY_SECRET_KEY=notarealvalue",
            "GITLAB_TOKEN=glpat-" + "notarealvalue",
            "POSTGRES_PASSWORD=notarealvalue",
            "MY_APP_SECRET=notarealvalue",
            "--env=GITLAB_TOKEN=glpat-" + "notarealvalue",
        ],
    )
    def test_credential_assignment_loses_its_value(self, arg: str) -> None:
        redacted = redact_secrets(arg)
        assert "notarealvalue" not in redacted, f"{arg!r} published its value as {redacted!r}"

    @pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "FACTORY_SECRET_KEY", "GITLAB_TOKEN", "POSTGRES_PASSWORD"])
    def test_the_variable_name_is_kept(self, name: str) -> None:
        # The name is what makes a failure diagnosable; only the value is a secret.
        assert name in redact_secrets(f"{name}=notarealvalue")


class TestNonCredentialArgsAreUntouched:
    @pytest.mark.parametrize(
        "arg",
        [
            "DATABASE_NAME=orders",
            "PYTHONPATH=/app/src",
            "COVERAGE_FILE=/tmp/.coverage",
            "T3_E2E_TARGET=dev",
            "--keyfile=/etc/ssl/app.pem",
            "monkey=1",
            "the bearer of this note",
            "https://example.test:8443?next=a@b",
            '{"name": "abc123XYZ"}',
            "ssh://git@host.test",
            "ssh://abcdefghijk@host.test",
        ],
    )
    def test_ordinary_assignment_is_unchanged(self, arg: str) -> None:
        assert redact_secrets(arg) == arg, "redacting a non-credential argument makes a failure unreadable"


class TestExistingCoverageUnchanged:
    def test_authorization_header_is_still_redacted(self) -> None:
        assert "notarealvalue" not in redact_secrets("Authorization: Bearer notarealvalue")

    def test_query_parameter_is_still_redacted(self) -> None:
        assert "notarealvalue" not in redact_secrets("https://example.test/api?token=notarealvalue&page=2")

    def test_a_plain_word_is_untouched(self) -> None:
        assert redact_secrets("migrate") == "migrate"


class TestCredentialNamesAreRedactedWhateverTheirPrefix:
    @pytest.mark.parametrize(
        ("arg", "expected"),
        [
            ("refresh_token=notarealvalue", "refresh_token=<redacted>"),
            ("client_secret=notarealvalue", "client_secret=<redacted>"),
            ("db_password=notarealvalue", "db_password=<redacted>"),
            ("key=notarealvalue", "key=<redacted>"),
            ("--api-key=notarealvalue", "--api-key=<redacted>"),
        ],
    )
    def test_the_name_survives_and_the_value_is_lost(self, arg: str, expected: str) -> None:
        assert redact_secrets(arg) == expected


class TestCredentialHeadersAreRedacted:
    @pytest.mark.parametrize(
        ("arg", "expected"),
        [
            ("PRIVATE-TOKEN: notarealvalue", "PRIVATE-TOKEN: <redacted>"),
            ("X-Gitlab-Token: notarealvalue", "X-Gitlab-Token: <redacted>"),
            ("X-Api-Key: notarealvalue", "X-Api-Key: <redacted>"),
            ("curl -sSHX-Api-Key:notarealvalue", "curl -sSHX-Api-Key: <redacted>"),
            (f"X-{'a' * 54}-Key: notarealvalue", f"X-{'a' * 54}-Key: <redacted>"),
        ],
    )
    def test_the_name_survives_and_the_value_is_lost(self, arg: str, expected: str) -> None:
        assert redact_secrets(arg) == expected


class TestBearerUserinfoAndQuotedCredentialsAreRedacted:
    @pytest.mark.parametrize(
        ("arg", "expected"),
        [
            ("retry with bearer abc123XYZ now", "retry with bearer <redacted> now"),
            ("https://user:abc123XYZ@host.test:8443/path", "https://user:<redacted>@host.test:8443/path"),
            ("redis://:abc123XYZ@cache.test:6379/0", "redis://:<redacted>@cache.test:6379/0"),
            ("http://:abc123XYZ@host.test/x", "http://:<redacted>@host.test/x"),
            ("scheme://abc123XYZ@host.test", "scheme://<redacted>@host.test"),
            ("scheme://abc_xyz@host.test", "scheme://<redacted>@host.test"),
            ("scheme://abc-xyz@host.test", "scheme://<redacted>@host.test"),
            ("scheme://abcdefghijkl@host.test", "scheme://<redacted>@host.test"),
            ('{"access_token": "abc123XYZ"}', '{"access_token": "<redacted>"}'),
            ('{"client_secret":"abc123XYZ"}', '{"client_secret":"<redacted>"}'),
            ("{'password': 'abc123XYZ'}", "{'password': '<redacted>'}"),
            ('{"api-key" : "abc123XYZ"}', '{"api-key" : "<redacted>"}'),
        ],
    )
    def test_the_surrounding_text_survives_and_the_value_is_lost(self, arg: str, expected: str) -> None:
        assert redact_secrets(arg) == expected


def _best_cpu_time(message: str, read: Callable[[str], object] = redact_secrets) -> float:
    # CPU time, not wall time: a process descheduled on a loaded box must not skew the ratio.
    best = float("inf")
    for _ in range(TIMING_REPEATS):
        started = time.process_time()
        read(message)
        best = min(best, time.process_time() - started)
    return best


class TestRedactionCostIsLinearInMessageLength:
    @pytest.mark.parametrize(
        ("unit", "tail"),
        [
            ("a-", "token=notarealvalue"),
            ("x-", "X-Api-Key: notarealvalue"),
            ("bearer ", "Bearer notarealvalue"),
            ("://a:", "://user:notarealvalue@host"),
            ('"a-', '"client_secret": "notarealvalue"'),
        ],
    )
    def test_a_longer_repetitive_message_costs_proportionally_more_and_is_still_redacted(
        self, unit: str, tail: str
    ) -> None:
        short = f"{unit * CHAIN_UNITS} {tail}"
        long = f"{unit * CHAIN_UNITS * CHAIN_GROWTH} {tail}"

        assert "notarealvalue" not in redact_secrets(long)
        assert _best_cpu_time(long) / _best_cpu_time(short) < MAX_COST_GROWTH

    @pytest.mark.parametrize("word", ["token", "PassWord"])
    def test_a_long_run_of_credential_words_is_read_within_budget_and_its_credential_still_found(
        self, word: str
    ) -> None:
        message = word * (CREDENTIAL_RUN_CHARACTERS // len(word)) + ' password: "notarealvalue"'

        assert shows_credential(message)
        assert "notarealvalue" not in scrub(message)
        assert _best_cpu_time(message, read=lambda text: (shows_credential(text), scrub(text))) < READ_BUDGET_SECONDS


@pytest.mark.parametrize(
    ("remote", "shown"),
    [
        (
            "https://x-access-token:ghs_abcdef123456@github.com/acme/widget.git",
            "https://<redacted>@github.com/acme/widget.git",
        ),
        ("https://oauth2:glpat-abcdef123456@gitlab.com/group/repo.git", "https://<redacted>@gitlab.com/group/repo.git"),
        (
            "https://gitlab.com/group/repo.git?private_token=abc123",
            "https://gitlab.com/group/repo.git?private_token=<redacted>",
        ),
        ("https://github.com/acme/widget.git", "https://github.com/acme/widget.git"),
        ("git@github.com:acme/widget.git", "git@github.com:acme/widget.git"),
    ],
)
def test_a_remote_named_in_a_message_keeps_its_path_and_loses_its_credentials(remote: str, shown: str) -> None:
    assert scrub(remote) == shown


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("https://github.com/acme/widget.git", "https://github.com/acme/widget.git"),
        ("https://user:s3cr3t-value@github.com/acme/widget.git", f"https://{REDACTED}@github.com/acme/widget.git"),
        (
            "https://ghp_abcdef123456@github.com:8443/a/b?token=s3cr3t-value#s3cr3t-value",
            f"https://{REDACTED}@github.com:8443/a/b",
        ),
        ("git@github.com:acme/widget.git", f"{REDACTED}@github.com:acme/widget.git"),
        ("https://host:notaport/a", REDACTED),
        ("", ""),
    ],
    ids=["plain", "user-and-password", "token-port-query-fragment", "scp-style", "unparseable", "empty"],
)
def test_an_address_is_shown_without_its_user_part_query_or_fragment(url: str, shown: str) -> None:
    assert shown_address(url) == shown


@pytest.mark.parametrize(
    "url",
    [
        "https://",
        "https:hidden1@github.com/a/b",
        "hidden1://hidden2@",
        "https://hidden1@hidden2@github.com/a/b",
        "hidden1@hidden2@github.com:a/b",
        "https://github.com/a/hidden1@hidden2/b",
        "github.com:a/hidden1@hidden2",
        "https://hidden1:hid/den2@github.com/a/b",
        "https://hid/den1@github.com/a/b",
        "hidden1:hid/den2@github.com:a/b",
        "https://hidden1:hidden2@github.com/a/b?q=hidden3#hidden4",
        "hidden1@github.com:a/b?q=hidden3#hidden4",
    ],
    ids=[
        "scheme-without-host",
        "scheme-without-slashes",
        "unknown-scheme-user-only",
        "double-at",
        "scp-double-at",
        "at-in-path",
        "scp-at-in-path",
        "user-with-colon-and-slash",
        "user-with-slash",
        "scp-user-with-colon-and-slash",
        "query-and-fragment",
        "scp-query-and-fragment",
    ],
)
def test_no_part_of_a_malformed_address_user_part_survives(url: str) -> None:
    shown = shown_address(url)

    assert "hidden" not in shown
    assert "den1" not in shown
    assert "den2" not in shown
    assert shown.replace(f"{REDACTED}@", "").count("@") == 0


@pytest.mark.parametrize(
    "text",
    [
        'password = "hunter2-fixture"',
        "token = 'abc-fixture'",
        'API_KEY: "k-fixture"',
        *(
            pytest.param(f'{NAME_RUN[:length]}{word}: "notarealvalue"', id=f"{length}-characters-before-{word}")
            for length in (63, 64, 200)
            for word in CREDENTIAL_WORDS
        ),
    ],
)
def test_a_quoted_literal_after_a_credential_word_is_scrubbed(text: str) -> None:
    assert scrub(text).endswith(REDACTED)
    assert carries_secret(text)


@pytest.mark.parametrize("text", ["password:\n  token: x", "token:\n  secret: abc123", "password:\n  hunter2-fixture"])
def test_after_a_credential_name_with_no_value_the_next_line_value_is_scrubbed(text: str) -> None:
    assert scrub(text).endswith(REDACTED)


@pytest.mark.parametrize("text", ["the token-capture block", "the secret_key fixture", "the password field"])
def test_a_credential_word_without_a_value_carries_no_secret(text: str) -> None:
    assert not carries_secret(text)


@pytest.mark.parametrize(
    "value", ["str", "changeme", "<your key here>", "${DB_PASSWORD}", "example-value", "get_secret('db')", "len)"]
)
def test_a_placeholder_a_type_or_a_call_is_no_secret(value: str) -> None:
    assert not looks_like_secret(value)


@pytest.mark.parametrize("text", ["sorted(items, key=len)", "def login(password: str)", "token: str"])
def test_code_naming_a_credential_carries_no_secret(text: str) -> None:
    assert not carries_secret(text)


def test_a_real_looking_quoted_literal_is_a_secret() -> None:
    assert carries_secret('password = "Xk9!fLq2pZ"')
