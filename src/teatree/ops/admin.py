from typing import override

from django.apps import apps
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import models
from django.forms import ModelForm
from django.http import HttpRequest

from teatree.core.admin import ReadOnlyAdmin, register_read_only_defaults
from teatree.ops.models import ForgeWrite, Operator, RunGrantDelivery, UserSecret
from teatree.ops.models.operator import OperatorRoleError

_ROLE_RECORD = ("role", "role_changed_by", "role_changed_at", "role_changed_from")


@admin.register(Operator)
class OperatorAdmin(admin.ModelAdmin):
    """Only a signed-in admin changes the registry; every role change goes through Operator.objects.set_role."""

    list_display = ("gitlab_handle", "role", "team", "slack_id", "active", "role_changed_by", "role_changed_at")
    list_filter = ("role", "active")
    search_fields = ("gitlab_handle", "slack_id")
    _RECORD = ("holds_merge_pool", "role_changed_by", "role_changed_at", "role_changed_from")

    @staticmethod
    def _acting_admin(request: HttpRequest) -> Operator | None:
        # A null user id would match every registry row with no linked user.
        if request.user.pk is None:
            return None
        return Operator.objects.admins().filter(user_id=request.user.pk).first()

    @override
    def has_add_permission(self, request: HttpRequest) -> bool:
        return self._acting_admin(request) is not None and super().has_add_permission(request)

    @override
    def has_change_permission(self, request: HttpRequest, obj: Operator | None = None) -> bool:
        return self._acting_admin(request) is not None and super().has_change_permission(request, obj)

    @override
    def has_delete_permission(self, request: HttpRequest, obj: Operator | None = None) -> bool:
        return self._acting_admin(request) is not None and super().has_delete_permission(request, obj)

    @override
    def get_readonly_fields(self, request: HttpRequest, obj: Operator | None = None) -> tuple[str, ...]:
        return self._RECORD if obj is not None else ("role", *self._RECORD)

    @override
    def get_form(
        self, request: HttpRequest, obj: Operator | None = None, change: bool = False, **kwargs: object
    ) -> type[ModelForm]:
        form = super().get_form(request, obj, change, **kwargs)
        actor = self._acting_admin(request)

        class RoleChangeChecked(form):
            def clean_role(self) -> str:
                role = str(self.cleaned_data.get("role", ""))
                if self.instance.pk is not None and role != self.instance.role:
                    by = actor.gitlab_handle if actor else ""
                    try:
                        Operator.objects.check_role_change(self.instance.gitlab_handle, role, by=by)
                    except OperatorRoleError as refused:
                        raise ValidationError(str(refused)) from refused
                return role

        return RoleChangeChecked

    @override
    def save_model(self, request: HttpRequest, obj: Operator, form: ModelForm, change: bool) -> None:
        actor = self._acting_admin(request)
        if change and "role" in form.changed_data:
            stored_handle = Operator.objects.filter(pk=obj.pk).values_list("gitlab_handle", flat=True).get()
            by = actor.gitlab_handle if actor else ""
            Operator.objects.set_role(stored_handle, form.cleaned_data["role"], by=by, where="registry page")
            obj.refresh_from_db(fields=list(_ROLE_RECORD))
        super().save_model(request, obj, form, change)


@admin.register(RunGrantDelivery)
class RunGrantDeliveryAdmin(ReadOnlyAdmin):
    ordering = ("-recorded_at",)


@admin.register(ForgeWrite, UserSecret)
class TokenFingerprintAdmin(ReadOnlyAdmin):
    """A token's fingerprint recognises the token, so its column stays off the list like the token itself."""

    @staticmethod
    @override
    def is_masked(field: models.Field) -> bool:
        return field.name == "fingerprint" or ReadOnlyAdmin.is_masked(field)


# Last on purpose: every ops model without a hand-written admin above gets the read-only default.
register_read_only_defaults(admin.site, apps.get_app_config("ops").get_models())
