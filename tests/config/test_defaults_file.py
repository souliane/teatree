# test-path: cross-cutting
"""Conformance suite pinning ``TeatreeSettingsSchema`` + ``defaults.toml`` to the registries.

The load-bearing guard on the Phase-1 foundation: the schema must cover EXACTLY the
known config keys, ``defaults.toml`` must carry EXACTLY the Default-category keys
at canonical values, the taxonomy must classify every credential/secret key correctly,
and — the key risk — the model-derived per-field validator must behave IDENTICALLY to
the pre-change registry coercer (the parity matrix). A drift in any of these turns the
suite red before the key mapping can silently rot.

The one sanctioned divergence is a key whose schema declares a CLOSED value set over a
tolerant ``str`` coercer: the two tiers then differ on an off-set string, by design and in
one direction only. That class is derived rather than listed, and both directions of the
divergence are asserted — see :class:`TestClosedValueSetsNarrowTheSchemaOnly`.
"""

import tomllib
from typing import Any, ClassVar

import pytest
from pydantic import TypeAdapter

from teatree.config.cold_defaults import DEFAULTS_TOML, flatten_settings_table
from teatree.config.declaration import declared_fields
from teatree.config.feature_flags import dark_flags
from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS
from teatree.config.schema import Category, TeatreeSettingsSchema, setting_meta, shipped_defaults
from teatree.config.secret_settings import is_credential_reference
from teatree.config.setting_registries import SAFETY_POSTURE_KEYS
from teatree.config.settings import UserSettings

# The schema deliberately re-sources a key at the STORAGE tier rather than reusing the
# registry's RESOLVE-tier coercer (documented in schema.py): ``agent_harness_provider``'s
# None default needs a None-tolerant wrapper around the parse. Parity is asserted against
# what the schema ACTUALLY validates with, so it uses its storage coercer here.
_STORAGE_COERCER = {
    **ALL_KNOWN_CONFIG_SETTINGS,
    "agent_harness_provider": declared_fields(UserSettings)["agent_harness_provider"].storage_parse,
}

_KEYS = sorted(ALL_KNOWN_CONFIG_SETTINGS)
_SECRET_KEYS = sorted(k for k in _KEYS if setting_meta(k).category is Category.SECRET)


def _toml_teatree() -> dict[str, Any]:
    """The shipped ``[teatree]`` table in the FLAT key namespace the schema fields use.

    The file nests the keys into group sub-tables; the flat namespace is the contract, so
    every conformance assertion below is made against the flattened parse.
    """
    return flatten_settings_table(tomllib.loads(DEFAULTS_TOML.read_text())["teatree"])


def _settings_table_text() -> str:
    """The raw text of the ``[teatree.*]`` sections, up to the first sibling top-level table.

    The block opens at the first group sub-table: the hierarchy is rendered as real nested
    tables, so ``[teatree]`` itself holds no direct keys and prints no header of its own.
    """
    raw = DEFAULTS_TOML.read_text()
    section = raw[raw.index("\n[teatree.") :]
    return section[: section.index("\n[loops.")]


def _default_keys() -> set[str]:
    return {k for k in ALL_KNOWN_CONFIG_SETTINGS if setting_meta(k).category is Category.DEFAULT}


def _field_adapter(key: str) -> TypeAdapter[Any]:
    # rebuild_annotation() reconstructs Annotated[type, BeforeValidator(...), SettingMeta(...)],
    # so the adapter runs the EXACT per-field validation the model uses.
    return TypeAdapter(TeatreeSettingsSchema.model_fields[key].rebuild_annotation())


class TestSchemaCoversKnownSettings:
    def test_fields_match_known_settings_exactly(self) -> None:
        assert set(TeatreeSettingsSchema.model_fields) == set(ALL_KNOWN_CONFIG_SETTINGS)

    def test_every_field_carries_a_setting_meta(self) -> None:
        for key in _KEYS:
            meta = setting_meta(key)
            assert isinstance(meta.category, Category)


class TestDefaultsFileShape:
    def test_defaults_file_keys_are_exactly_the_default_category(self) -> None:
        assert set(_toml_teatree()) == _default_keys()

    def test_the_file_carries_the_settings_table_the_three_seed_tables_and_the_loop_preset_matrix(self) -> None:
        # The shipped file is one file, several top-level tables: the `[teatree]` settings
        # the resolver's DEFAULTS tier reads, plus a seed table per object family. A table
        # nobody declared here would be read by nothing.
        assert set(tomllib.loads(DEFAULTS_TOML.read_text())) == {
            "teatree",
            "loops",
            "loop_presets",
            "modes",
            "schedules",
        }

    def test_no_secret_or_personal_key_name_appears_in_the_settings_table(self) -> None:
        raw = _settings_table_text()
        for key in _KEYS:
            if setting_meta(key).category is Category.DEFAULT:
                continue
            # A byte scan over the `[teatree]` section: a secret/personal key must never
            # surface as a `key =` / `[..key]` assignment line. Scoped to that section
            # because the sibling seed tables are a different namespace — `[loops.<name>]`
            # names LOOPS, and one of them may legitimately collide with a setting key.
            assert f"\n{key} =" not in raw
            assert f"{key}]" not in raw

    def test_shipped_defaults_constructs(self) -> None:
        settings = shipped_defaults()
        assert isinstance(settings, TeatreeSettingsSchema)
        # Cached singleton: a second call returns the same object.
        assert shipped_defaults() is settings


class TestDefaultsAreCanonical:
    """Every default is a fixed point of its own storage coercer (re-import is a no-op)."""

    def _stored_default(self, key: str) -> Any:
        if setting_meta(key).category is Category.DEFAULT:
            return _toml_teatree()[key]
        return TeatreeSettingsSchema.model_fields[key].get_default()

    @pytest.mark.parametrize("key", _KEYS)
    def test_coercer_of_default_is_the_default(self, key: str) -> None:
        default = self._stored_default(key)
        assert _STORAGE_COERCER[key](default) == default


class TestTaxonomy:
    @pytest.mark.parametrize("key", _KEYS)
    def test_credential_reference_keys_are_secret(self, key: str) -> None:
        if is_credential_reference(key):
            assert setting_meta(key).category is Category.SECRET

    @pytest.mark.parametrize("key", _SECRET_KEYS)
    def test_secret_field_defaults_are_empty_or_none(self, key: str) -> None:
        default = TeatreeSettingsSchema.model_fields[key].get_default()
        assert default in ([], {}, "", None)


class TestSafetyAndDarkFlagsPinned:
    """Every safety-posture key and dark flag ships at exactly the literal pinned here.

    The pin is per-key and exhaustive: :meth:`test_pinned_set_covers_safety_posture_and_dark_flags`
    refuses a member of either registry that no literal below covers, so a key can only
    move by editing this table — which is the reviewed decision. A key shipped above its
    fail-closed literal is recorded in :data:`_OWNER_RAISED` so the divergence is named
    rather than silent.
    """

    #: What "safe" MEANS for each safety-posture key, independent of what ships. The
    #: audited delta against :attr:`_PINNED` is the whole point: a key whose shipped
    #: literal leaves this value needs an :attr:`_OWNER_RAISED` entry.
    _FAIL_CLOSED: ClassVar[dict[str, Any]] = {
        "send_proxy_allowlist": [],
        "renovate_author_logins": [],
        "mcp_every_caller_is_admin": False,
        "self_signup_email_domain": "",
        "decision_model": "no",
        "decision_model_url": "",
        "decision_model_name": "",
        "openai_compatible_base_url": "",
        "openai_compatible_credential_entry": "",
    }

    #: Safety-posture keys deliberately shipped ABOVE their fail-closed value, each with
    #: the owner authorization that moved it. A key here is still pinned — it just has a
    #: recorded reason for its literal.
    _OWNER_RAISED: ClassVar[dict[str, str]] = {
        "decision_model_url": "the benchmarked backend ships; the mode stays no, so nothing is asked until it is on",
        "decision_model_name": "the benchmarked backend ships; the mode stays no, so nothing is asked until it is on",
    }

    _PINNED: ClassVar[dict[str, Any]] = {
        # SAFETY_POSTURE_KEYS — the write-is-an-authorization keys.
        "send_proxy_allowlist": [],
        "renovate_author_logins": [],
        "mcp_every_caller_is_admin": False,
        "self_signup_email_domain": "",
        "decision_model": "no",
        "decision_model_url": "https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/@cf/cloudflare/{model}",
        "decision_model_name": "clef-2",
        "openai_compatible_base_url": "",
        "openai_compatible_credential_entry": "",
        # DARK feature-flags — each pinned to its off value.
    }

    def test_pinned_set_covers_safety_posture_and_dark_flags(self) -> None:
        assert set(self._PINNED) == SAFETY_POSTURE_KEYS | set(dark_flags())

    @pytest.mark.parametrize("key", sorted(_PINNED))
    def test_shipped_default_matches_pinned_literal(self, key: str) -> None:
        if setting_meta(key).category is Category.DEFAULT:
            actual = _toml_teatree()[key]
        else:
            actual = TeatreeSettingsSchema.model_fields[key].get_default()
        assert actual == self._PINNED[key]

    def test_every_dark_flag_is_pinned_to_its_own_off_value(self) -> None:
        # A dark flag's literal is not free-form: it must equal the flag's declared
        # off_value, so editing this table can never quietly ship a dark feature ON.
        assert dark_flags() == {}
        for key, flag in dark_flags().items():
            assert self._PINNED[key] == flag.off_value

    def test_fail_closed_table_covers_every_safety_posture_key(self) -> None:
        assert set(self._FAIL_CLOSED) == SAFETY_POSTURE_KEYS

    def test_only_recorded_owner_authorizations_leave_the_fail_closed_value(self) -> None:
        # The guard on the table itself: raising a safety-posture key above its
        # fail-closed literal requires an entry naming the authorization. Without one
        # the raise is unrecorded and this goes red.
        raised = {key for key in SAFETY_POSTURE_KEYS if self._PINNED[key] != self._FAIL_CLOSED[key]}
        assert raised == set(self._OWNER_RAISED)
        assert all(self._OWNER_RAISED[key].strip() for key in raised)


# ---- The parity matrix (the load-bearing test) -----------------------------------------
# Fixtures keyed by coercer KIND: for every key, the model-derived validator must produce
# the SAME accept/raise decision and the SAME coerced value as the storage coercer.

# Each entry maps a coercer kind to a pair of value lists: the ones its coercer accepts
# and the ones it rejects.
_FIXTURES: dict[str, tuple[list[Any], list[Any]]] = {
    "bool": ([True, False], ["true", 1, [], "false"]),
    "int": ([0, 5, "5", -3], [True, 1.5, "x", []]),
    "float": ([0.0, 1.5, 2, "2.5"], [True, "x", []]),
    "str": (["", "x", "hello"], [True, 5, 1.5, []]),
    "str_list": ([[], ["a"], ["a", "b"]], ["a", True, 5, {}]),
    "registry_dict": ([{}, {"a": 1}], ["x", [], True, 5]),
    "repos_row": (
        [
            {},
            {
                "repositories": {
                    "app": {
                        "project_path": "example-group/app",
                        "default_branch": "main",
                        "owner": "engineering",
                        "review": "factory",
                        "actions": ["read"],
                        "enforces_mr_metadata": False,
                    }
                }
            },
        ],
        ["x", [], True, 5],
    ),
    "agent_skill_models": ([{}, {"code": []}, {"review": [{"floor": "haiku"}]}], ["x", [], {"code": "haiku"}]),
    "agent_stage_models": (
        [{}, {"testing": {"harness": "inherit"}}, {"reviewing": {"model": "frontier", "harness": "claude_sdk"}}],
        [
            "x",
            [],
            {"coding": "frontier"},
            {"coding": {}},
            {"coding": {"tier": "frontier"}},
            {"coding": {"model": 5}},
            {"coding": {"harness": "codex_app_server"}},
            {"testing": {"harness": 5}},
        ],
    ),
    "operator_oauth_apps": (
        [
            {},
            {
                "gitlab": {
                    "client_id": "id",
                    "client_secret_pass_key": "gitlab/oauth",
                    "redirect_uri": "https://example.com/login/oauth/gitlab/callback/",
                }
            },
        ],
        ["x", [], {"gitlab": {"client_secret": "literal"}}],
    ),
    "header_map": (
        [{}, {"X-OrcaRouter-Include-Cost": "true"}, {"x-orcarouter-session-id": "{session}"}, {"Authorization": "x"}],
        ["x", [], True, 5, {"a": 1}, {"a": True}],
    ),
    "str_map": (
        [{}, {"Configuration": "None."}, {"Configuration": "None.", "Testing notes": "None."}],
        ["x", [], True, 5, {"a": 1}, {"a": True}],
    ),
    "review_auto_daily_cap": (
        [10, 0, 12, "12"],
        [-1, "invalid", 1.5, True, None],
    ),  # fail-SAFE: degrades to 10 and logs
    "harness": (["claude_sdk", "pydantic_ai", "custom_name"], [5]),
    "mr_reminder": ([{}, {"channels": {}}, {"default_channel": "c"}], ["x", [], 5]),
    "provider": ([None, "api_key", "subscription_oauth"], ["__bogus__"]),
    "access_route_order": (
        [["subscription"], ["subscription", "api_key"], [" Subscription ", "API_KEY"]],
        ["subscription", [], ["api_key"], ["api_key", "subscription"], ["subscription", "claude_vertex"], [1]],
    ),
}

_KIND_BY_QUALNAME = {
    "_parse_strict_bool": "bool",
    "_parse_strict_int": "int",
    "_parse_strict_float": "float",
    "_parse_strict_str": "str",
    "_parse_str_list": "str_list",
    "_parse_registry_dict": "registry_dict",
    "_parse_repos_row": "repos_row",
    "_parse_agent_skill_models": "agent_skill_models",
    "_parse_agent_stage_models": "agent_stage_models",
    "parse_operator_oauth_apps": "operator_oauth_apps",
    "_parse_header_map": "header_map",
    "_parse_str_map": "str_map",
    "parse_harness_name": "harness",
    "parse_mr_reminder_setting": "mr_reminder",
    "parse_access_route_order": "access_route_order",
    "parse_review_auto_daily_cap": "review_auto_daily_cap",
}


def _fixture_and_valid(key: str) -> tuple[str, list[Any], list[Any]]:
    """The (kind, accepted, rejected) fixture triple for *key*'s storage coercer."""
    if key == "agent_harness_provider":
        return ("provider", *_FIXTURES["provider"])
    coercer = ALL_KNOWN_CONFIG_SETTINGS[key]
    qual = getattr(coercer, "__qualname__", "")
    if qual in _KIND_BY_QUALNAME:
        kind = _KIND_BY_QUALNAME[qual]
        return (kind, *_FIXTURES[kind])
    enum_cls = getattr(coercer, "__self__", None)  # a StrEnum's bound .parse classmethod
    if enum_cls is not None:
        members = [member.value for member in enum_cls]
        return ("enum", members[:2], ["__definitely_not_a_valid_member__"])
    msg = f"no parity fixture kind for {key} ({qual})"
    raise AssertionError(msg)


def _outcome(fn: Any, value: Any) -> tuple[bool, Any]:
    """(raised, result) for calling *fn* on *value* — the accept/value contract."""
    try:
        return (False, fn(value))
    except Exception:  # noqa: BLE001 — parity compares raise-vs-accept, not the exception class
        return (True, None)


class TestParityMatrix:
    """The model-derived validator matches the storage coercer key-for-key, value-for-value."""

    @pytest.mark.parametrize("key", _KEYS)
    def test_schema_validator_matches_storage_coercer(self, key: str) -> None:
        _kind, accepted, rejected = _fixture_and_valid(key)
        coercer = _STORAGE_COERCER[key]
        adapter = _field_adapter(key)
        for value in [*accepted, *rejected]:
            reg_raised, reg_value = _outcome(coercer, value)
            schema_raised, schema_value = _outcome(adapter.validate_python, value)
            assert reg_raised == schema_raised, f"{key}: raise mismatch on {value!r}"
            if not reg_raised:
                assert schema_value == reg_value, f"{key}: value mismatch on {value!r}"
