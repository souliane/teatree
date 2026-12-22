class SecretValueError(ValueError):
    pass


def one_line_value(raw: str) -> str:
    value = raw.removesuffix("\n").removesuffix("\r")
    if not value.strip():
        msg = "the value is empty"
        raise SecretValueError(msg)
    if "\n" in value or "\r" in value:
        msg = "the value spans several lines; a secret is one line"
        raise SecretValueError(msg)
    if "\0" in value:
        msg = "the value holds a NUL byte"
        raise SecretValueError(msg)
    return value
