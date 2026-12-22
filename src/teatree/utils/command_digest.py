import hashlib


def command_digest(text: str, kind: str) -> str:
    return hashlib.sha256(f"{kind}\0{text}".encode()).hexdigest()


def direction_with_id(text: str, command_id: str) -> str:
    return f"[{command_id}] {text}"
