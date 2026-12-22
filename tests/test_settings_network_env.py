from tests._settings_probe import import_settings, settings_values

_NETWORK = (
    "ALLOWED_HOSTS",
    "CSRF_TRUSTED_ORIGINS",
    "SECURE_PROXY_SSL_HEADER",
    "SESSION_COOKIE_SECURE",
    "CSRF_COOKIE_SECURE",
)


def test_without_environment_the_defaults_are_unchanged() -> None:
    assert settings_values(*_NETWORK) == {
        "ALLOWED_HOSTS": ["localhost", "127.0.0.1", "[::1]"],
        "CSRF_TRUSTED_ORIGINS": [],
        "SECURE_PROXY_SSL_HEADER": None,
        "SESSION_COOKIE_SECURE": False,
        "CSRF_COOKIE_SECURE": False,
    }


def test_the_tailnet_environment_opens_that_host_origin_and_proxy_header() -> None:
    loaded = settings_values(
        *_NETWORK,
        FACTORY_ALLOWED_HOSTS="box.example.ts.net",
        FACTORY_CSRF_TRUSTED_ORIGINS="https://box.example.ts.net:8443",
        FACTORY_TRUST_FORWARDED_PROTO="1",
    )

    assert loaded == {
        "ALLOWED_HOSTS": ["localhost", "127.0.0.1", "[::1]", "box.example.ts.net"],
        "CSRF_TRUSTED_ORIGINS": ["https://box.example.ts.net:8443"],
        "SECURE_PROXY_SSL_HEADER": ["HTTP_X_FORWARDED_PROTO", "https"],
        "SESSION_COOKIE_SECURE": True,
        "CSRF_COOKIE_SECURE": True,
    }


def test_the_proxy_header_stays_off_for_a_blank_value() -> None:
    assert settings_values("SECURE_PROXY_SSL_HEADER", FACTORY_TRUST_FORWARDED_PROTO="") == {
        "SECURE_PROXY_SSL_HEADER": None
    }


def test_a_wildcard_host_stops_the_settings_import_with_the_variable_named() -> None:
    result = import_settings(FACTORY_ALLOWED_HOSTS="*")

    assert result.returncode != 0
    assert "FACTORY_ALLOWED_HOSTS" in result.stderr
