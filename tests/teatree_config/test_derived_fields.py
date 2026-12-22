"""The owner's handles are derived from the operator registry, never stored."""

from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.config import get_effective_settings
from teatree.config.resolution import get_effective_setting
from teatree.core.models import ConfigSetting, OperatorIdentity
from tests._owner_aliases import register_owner_aliases


class TestOwnerAliasesAreDerived(TestCase):
    def test_nothing_registered_resolves_no_alias(self) -> None:
        assert get_effective_settings().user_identity_aliases == []

    def test_the_active_superusers_forge_handles_resolve_in_registration_order(self) -> None:
        register_owner_aliases("zoe", "adam")
        register_owner_aliases("adam", platform="github")

        assert get_effective_settings().user_identity_aliases == ["zoe", "adam"]

    def test_a_colleague_an_inactive_owner_and_a_chat_handle_are_not_aliases(self) -> None:
        user_model = get_user_model()
        colleague = user_model.objects.create_user("colleague")
        retired = user_model.objects.create_user("retired", is_superuser=True, is_active=False)
        owner = user_model.objects.create_user("owner", is_superuser=True)
        OperatorIdentity.objects.create(user=colleague, platform="gitlab", handle="a-colleague")
        OperatorIdentity.objects.create(user=retired, platform="gitlab", handle="retired-owner")
        OperatorIdentity.objects.create(user=owner, platform="slack", handle="U0OWNER")
        OperatorIdentity.objects.create(user=owner, platform="gitlab", handle="the-owner")

        assert get_effective_settings().user_identity_aliases == ["the-owner"]

    def test_a_stored_row_of_the_retired_setting_changes_nothing(self) -> None:
        ConfigSetting.objects.set_value("user_identity_aliases", ["stored-alias"])

        assert get_effective_settings().user_identity_aliases == []

    def test_a_single_key_read_of_the_derived_field_derives_it(self) -> None:
        register_owner_aliases("the-owner")

        assert get_effective_setting("user_identity_aliases") == ["the-owner"]
