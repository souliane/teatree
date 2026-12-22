"""``T3_*`` env-tier coercion, driven through the live resolver.

The env tier is the highest-precedence layer, so its coercers decide what a flag an
operator exported actually resolves to. Integration-first: the assertions go through
``env_setting_overrides``, the function the resolver itself calls, rather than the
parser in isolation.
"""

import pytest

from teatree.config.env_overrides import env_setting_overrides, read_env_setting_overrides
from teatree.config.setting_parsers import (
    _parse_env_allowed_hosts,
    _parse_env_bool,
    _parse_env_bool_default_off,
    _parse_env_bool_default_on,
    _parse_env_csrf_origins,
)


class TestEnvBoolRejectsWhatItCannotRead:
    """An unrecognised token RAISES rather than resolving to ``False``.

    Coercing a typo to ``False`` disables whichever control the operator was exporting,
    and the shell reports nothing — the flag simply does not take effect.
    """

    @pytest.mark.parametrize("token", ["1", "true", "TRUE", " yes ", "on"])
    def test_truthy_tokens(self, token: str) -> None:
        assert _parse_env_bool(token) is True

    @pytest.mark.parametrize("token", ["0", "false", "NO", " off "])
    def test_falsy_tokens(self, token: str) -> None:
        assert _parse_env_bool(token) is False

    @pytest.mark.parametrize("token", ["treu", "ture", "enabled", "2", "off!"])  # codespell:ignore ture
    def test_unrecognised_tokens_raise(self, token: str) -> None:
        with pytest.raises(ValueError, match="Invalid boolean env value"):
            _parse_env_bool(token)


class TestEnvBoolDefaultOn:
    """The default-ON sibling is unchanged: only an explicit off-value disables it."""

    @pytest.mark.parametrize(("token", "expected"), [("0", False), ("off", False), ("", True), ("treu", True)])
    def test_only_an_off_value_disables(self, token: str, *, expected: bool) -> None:
        assert _parse_env_bool_default_on(token) is expected


class TestARefusedValueIsCarried:
    """The refusal is REPORTED as well as raised, so a settings surface can name it.

    `env_setting_overrides` failing loud is right — resolving a misconfigured pin to
    anything at all would run the box on a value nobody chose. But the blast radius
    included the dash settings page, whose entire job is surfacing exactly this
    misconfiguration, and which died on it instead.
    """

    def test_the_read_reports_the_var_its_raw_value_and_the_parser_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_WORKER_QUIESCING", "treu")

        rejection = read_env_setting_overrides().rejected["worker_quiescing"]

        assert (rejection.env_var, rejection.raw) == ("T3_WORKER_QUIESCING", "treu")
        assert "treu" in rejection.message

    def test_the_other_vars_still_parse_alongside_a_refused_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_WORKER_QUIESCING", "treu")
        monkeypatch.setenv("T3_REVIEW_SKILL", "other-skill")

        read = read_env_setting_overrides()

        assert read.values["review_skill"] == "other-skill"
        assert "worker_quiescing" not in read.values

    def test_a_clean_environment_reports_no_refusal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_WORKER_QUIESCING", "true")

        read = read_env_setting_overrides()

        assert read.rejected == {}
        assert read.values["worker_quiescing"] is True

    def test_the_resolver_raises_the_parsers_own_error_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Carrying the refusal must not degrade it into a wrapper: the resolver re-raises
        # the parser's own exception object, so the message an operator sees is unchanged.
        monkeypatch.setenv("T3_WORKER_QUIESCING", "treu")
        carried = read_env_setting_overrides().rejected["worker_quiescing"].error

        with pytest.raises(ValueError, match="Invalid boolean env value") as raised:
            env_setting_overrides()

        assert type(raised.value) is type(carried)
        assert str(raised.value) == str(carried)


class TestAllowedHostsEnv:
    def test_empty_adds_no_host(self) -> None:
        assert _parse_env_allowed_hosts("") == []

    def test_only_separators_and_blanks_add_no_host(self) -> None:
        assert _parse_env_allowed_hosts(" , ,") == []

    def test_names_are_trimmed_and_kept_in_order(self) -> None:
        raw = " box.example.ts.net , box.local "
        assert _parse_env_allowed_hosts(raw) == ["box.example.ts.net", "box.local"]

    @pytest.mark.parametrize(
        "bad",
        ["*", ".example.com", "host:8443", "https://host", "host/path", "two words", "x..y", "-box.local", "box-"],
    )
    def test_a_wildcard_port_scheme_or_path_is_refused(self, bad: str) -> None:
        with pytest.raises(ValueError, match="FACTORY_ALLOWED_HOSTS"):
            _parse_env_allowed_hosts(f"box.local,{bad}")


class TestCsrfOriginsEnv:
    def test_empty_adds_no_origin(self) -> None:
        assert _parse_env_csrf_origins("") == []

    def test_an_https_origin_with_a_port_is_kept(self) -> None:
        raw = "https://box.example.ts.net:8443, http://localhost:8801"
        assert _parse_env_csrf_origins(raw) == ["https://box.example.ts.net:8443", "http://localhost:8801"]

    @pytest.mark.parametrize(
        "bad",
        [
            "box.example.ts.net",
            "ftp://host",
            "https://*.ts.net",
            "https://host/path",
            "https://",
            "https://host:notaport",
            "https://user@evil.com",  # privacy-scan:allow (deliberate userinfo-in-origin fixture, not PII)
            "https://user:secret@evil.com",  # privacy-scan:allow (deliberate userinfo-in-origin fixture, not PII)
            "HTTP://host",
            "https://host:",
            "https://host:99999",
            "https://x..y",
        ],
    )
    def test_a_bare_host_other_scheme_wildcard_path_or_bad_port_is_refused(self, bad: str) -> None:
        with pytest.raises(ValueError, match="FACTORY_CSRF_TRUSTED_ORIGINS"):
            _parse_env_csrf_origins(bad)


class TestOptInFlag:
    @pytest.mark.parametrize("raw", ["", "  ", "0", "false", "No", "off"])
    def test_unset_or_a_false_token_is_off(self, raw: str) -> None:
        assert _parse_env_bool_default_off(raw) is False

    @pytest.mark.parametrize("raw", ["1", "true", " YES ", "on"])
    def test_a_true_token_is_on(self, raw: str) -> None:
        assert _parse_env_bool_default_off(raw) is True

    def test_a_typo_is_refused_instead_of_silently_off(self) -> None:
        with pytest.raises(ValueError, match="Invalid boolean"):
            _parse_env_bool_default_off("treu")
