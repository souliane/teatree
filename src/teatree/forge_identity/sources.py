from teatree.utils import secrets


def read_entry(name: str) -> str:
    return secrets.read_pass(name)
