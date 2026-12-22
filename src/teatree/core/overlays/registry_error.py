from django.core.exceptions import ImproperlyConfigured
from pydantic import ValidationError


def invalid_registry_value(overlay_name: str, key: str, exc: ValidationError) -> ImproperlyConfigured:
    reason = "; ".join(error["msg"] for error in exc.errors())
    return ImproperlyConfigured(f"overlays registry for {overlay_name!r}: setting {key!r} is invalid: {reason}")
