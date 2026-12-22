"""The one upload the writer sends: a PNG or JPEG image, or a short WebM or MP4 clip, bounded in size."""

import base64
import binascii
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePath

MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_VIDEO_BYTES = 10 * 1024 * 1024
MAX_REQUEST_BYTES = (MAX_VIDEO_BYTES + 2) // 3 * 4 + 4096
_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
_UNSAFE_CHARACTERS = re.compile(r"[^A-Za-z0-9._-]+")
_PNG, _JPEG, _EBML = b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"\x1a\x45\xdf\xa3"
_FTYP_OFFSET = 4


@dataclass(frozen=True, slots=True)
class MediaKind:
    mime: str
    cap: int
    signature: bytes
    offset: int = 0

    def matches(self, content: bytes) -> bool:
        return content[self.offset : self.offset + len(self.signature)] == self.signature


_KINDS = {
    "png": MediaKind("image/png", MAX_IMAGE_BYTES, _PNG),
    "jpg": MediaKind("image/jpeg", MAX_IMAGE_BYTES, _JPEG),
    "jpeg": MediaKind("image/jpeg", MAX_IMAGE_BYTES, _JPEG),
    "webm": MediaKind("video/webm", MAX_VIDEO_BYTES, _EBML),
    "mp4": MediaKind("video/mp4", MAX_VIDEO_BYTES, b"ftyp", _FTYP_OFFSET),
}


class RefusedUploadError(ValueError):
    pass


def safe_file_name(name: str) -> str:
    stem, dot, suffix = _UNSAFE_CHARACTERS.sub("-", name).strip("-.").rpartition(".")
    return f"{stem[: 79 - len(suffix)].strip('-.')}{dot}{suffix}" if dot else stem[:80]


@dataclass(frozen=True, slots=True)
class MediaUpload:
    project: str
    file_name: str
    content: bytes

    def __post_init__(self) -> None:
        kind = _KINDS.get(PurePath(self.file_name).suffix.removeprefix(".").lower())
        if not _FILE_NAME.fullmatch(self.file_name) or kind is None:
            msg = "an upload is a PNG or JPEG image or a WebM or MP4 clip with a plain file name"
            raise RefusedUploadError(msg)
        if not kind.matches(self.content):
            msg = (
                f"{self.file_name} does not start like a {kind.mime.split('/')[1].upper()} file, so it is not uploaded"
            )
            raise RefusedUploadError(msg)
        if len(self.content) > kind.cap:
            msg = f"{self.file_name} is {len(self.content)} bytes, over the {kind.cap} a {kind.mime} upload may carry"
            raise RefusedUploadError(msg)

    @classmethod
    def parse(cls, body: Mapping[str, object]) -> "MediaUpload":
        project, file_name, encoded = body.get("project"), body.get("file_name"), body.get("content_base64")
        if not (isinstance(project, str) and isinstance(file_name, str) and isinstance(encoded, str)):
            msg = "an upload names a project, a file name and its content as base64 text"
            raise RefusedUploadError(msg)
        if len(encoded) > MAX_REQUEST_BYTES:
            msg = (
                f"the content is {len(encoded)} characters of base64, over the {MAX_REQUEST_BYTES} a request may carry"
            )
            raise RefusedUploadError(msg)
        try:
            content = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            msg = "the content is not valid base64"
            raise RefusedUploadError(msg) from exc
        return cls(project, file_name, content)

    def as_body(self) -> dict[str, str]:
        return {
            "project": self.project,
            "file_name": self.file_name,
            "content_base64": base64.b64encode(self.content).decode("ascii"),
        }

    @property
    def mime(self) -> str:
        return _KINDS[PurePath(self.file_name).suffix.removeprefix(".").lower()].mime
