from typing import Never

from teatree.forge_writer.fingerprint import fingerprint
from teatree.utils.forge import GIT_TOKEN_USERNAMES, PUSH_TOKEN_ENV


class TokenHandle:
    __slots__ = ("__token", "_forge")

    def __init__(self, token: str, *, forge: str = "gitlab") -> None:
        self.__token = token
        self._forge = forge

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.__token)

    def __repr__(self) -> str:
        return f"fp:{self.fingerprint}"

    def __str__(self) -> str:
        return repr(self)

    def __reduce__(self) -> Never:
        msg = "token handles cannot be serialized"
        raise TypeError(msg)

    def env(self) -> dict[str, str]:
        return {PUSH_TOKEN_ENV[self._forge]: self.__token}

    def value(self) -> str:
        return self.__token

    def git_login(self) -> str:
        return f"username={GIT_TOKEN_USERNAMES[self._forge]}\npassword={self.__token}\n"
