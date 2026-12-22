from typing import override

from django.contrib.auth.backends import ModelBackend
from django.http import HttpRequest


class PasswordFreeBackend(ModelBackend):
    @override
    def authenticate(self, request: HttpRequest | None, *args: object, **kwargs: object) -> None:
        return None
