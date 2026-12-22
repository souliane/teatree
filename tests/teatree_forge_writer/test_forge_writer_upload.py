"""The writer sends one kind of upload, a bounded PNG or JPEG image or WebM or MP4 clip, to a project it holds a token for, and refuses every other upload."""

import base64
import json

import httpx
import pytest

from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.relay import _UPLOAD_WAIT_SECONDS, ForgeWriterRefusedError, ForgeWriterRelay
from teatree.forge_writer.settings import DATA_UPLOAD_MAX_MEMORY_SIZE
from teatree.forge_writer.slack_log import _DRAIN_BUDGET_SECONDS, _POST_TIMEOUT_SECONDS, _SECRET_TIMEOUT_SECONDS
from teatree.forge_writer.tokens import BotTokenStore
from teatree.forge_writer.upload import MAX_IMAGE_BYTES, MAX_REQUEST_BYTES, MAX_VIDEO_BYTES
from tests._forge_writer_kit import GitLabAnswers, raw_write, token_store_learns, writer_on_socket

PRODUCT_TOKEN = "product-write-canary"
PROJECT = "example-group%2Fexample-product"
UPLOADS_URL = f"https://gitlab.com/api/v4/projects/{PROJECT}/uploads"
UPLOAD_ID = "0123456789abcdef0123456789abcdef"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 3
WEBM = b"\x1a\x45\xdf\xa3" + bytes(range(256)) * 40
MP4 = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 40
UPLOAD_ANSWER = {
    "alt": "login",
    "url": f"/uploads/{UPLOAD_ID}/login.png",
    "full_path": f"/-/project/1001/uploads/{UPLOAD_ID}/login.png",
    "markdown": f"![login](/uploads/{UPLOAD_ID}/login.png)",
}


@pytest.fixture(autouse=True)
def learning_forge():
    with token_store_learns():
        yield


def _store() -> BotTokenStore:
    return BotTokenStore(fetch=lambda: PRODUCT_TOKEN, api="https://gitlab.com/api/v4")


def _answering(answers: GitLabAnswers) -> None:
    answers.body = dict(UPLOAD_ANSWER)


def _body_of(file_name: str, content: bytes, project: str = PROJECT) -> dict[str, str]:
    return {
        "project": project,
        "file_name": file_name,
        "content_base64": base64.b64encode(content).decode("ascii"),
        "run": "run-1",
    }


def _post_upload(path: str, body: object) -> httpx.Response:
    with httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://forge-writer") as client:
        return client.post("/v1/upload", content=json.dumps(body), headers={"content-type": "application/json"})


class TestAnImageUpload:
    def test_a_png_reaches_the_uploads_of_its_project_under_the_bots_token_and_returns_the_markdown(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            _answering(answers)
            response = ForgeWriterRelay(path).upload(PROJECT, "login.png", PNG)

        assert (response.status_code, response.json()["markdown"]) == (201, UPLOAD_ANSWER["markdown"])
        (outbound,) = seen.gitlab
        assert (outbound.method, str(outbound.url)) == ("POST", UPLOADS_URL)
        assert outbound.headers["private-token"] == PRODUCT_TOKEN
        assert outbound.headers["content-type"].startswith("multipart/form-data")
        assert b'filename="login.png"' in outbound.content
        assert PNG in outbound.content

    def test_a_jpeg_arrives_byte_for_byte_though_its_base64_opens_with_a_slash(self) -> None:
        assert base64.b64encode(JPEG).startswith(b"/9j/")

        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            _answering(answers)
            ForgeWriterRelay(path).upload(PROJECT, "shot.jpg", JPEG)

        assert JPEG in seen.gitlab[0].content
        assert b"Content-Type: image/jpeg" in seen.gitlab[0].content

    def test_the_request_on_the_socket_holds_no_credential(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            _answering(answers)
            ForgeWriterRelay(path).upload(PROJECT, "login.png", PNG)

        (on_socket,) = seen.socket_requests
        assert on_socket["path"] == "/v1/upload"
        assert not {"private-token", "authorization", "cookie"} & on_socket.keys()

    def test_the_ledger_keeps_the_kind_and_the_result_and_neither_the_content_nor_the_upload_link(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            _answering(answers)
            ForgeWriterRelay(path).upload(PROJECT, "login.png", PNG)
            recorded = seen.ledger.latest(5)

        (entry,) = recorded
        assert (entry.kind, entry.status, entry.url) == ("upload", "landed", "")
        assert UPLOAD_ID not in json.dumps(entry.as_dict())

    def test_a_run_is_counted_per_run_and_the_next_upload_past_the_cap_is_refused_before_gitlab(self) -> None:
        with writer_on_socket(tokens=_store(), limits=WriteLimits(per_item_per_hour=2, per_day=300)) as (
            path,
            seen,
            answers,
        ):
            _answering(answers)
            relay = ForgeWriterRelay(path)
            relay.upload(PROJECT, "a.png", PNG)
            relay.upload(PROJECT, "b.png", PNG)
            with pytest.raises(ForgeWriterRefusedError, match="the cap"):
                relay.upload(PROJECT, "c.png", PNG)

        assert len(seen.gitlab) == 2

    def test_the_worst_case_of_the_writer_s_call_fits_inside_the_relay_s_wait(self) -> None:
        announce = _DRAIN_BUDGET_SECONDS + _SECRET_TIMEOUT_SECONDS + _POST_TIMEOUT_SECONDS
        with writer_on_socket(tokens=_store()) as (path, _seen, answers):
            _answering(answers)
            ForgeWriterRelay(path).upload(PROJECT, "login.png", PNG)

        (timeout,) = answers.timeouts
        assert timeout.connect + timeout.write + timeout.read + announce <= _UPLOAD_WAIT_SECONDS - 10.0

    def test_the_largest_upload_stays_under_the_request_size_the_writer_reads(self) -> None:
        assert MAX_REQUEST_BYTES <= DATA_UPLOAD_MAX_MEMORY_SIZE
        assert (MAX_VIDEO_BYTES + 2) // 3 * 4 < DATA_UPLOAD_MAX_MEMORY_SIZE


class TestAShortClipUpload:
    @pytest.mark.parametrize(
        ("file_name", "content", "mime"), [("run.webm", WEBM, "video/webm"), ("run.mp4", MP4, "video/mp4")]
    )
    def test_a_webm_or_an_mp4_reaches_the_uploads_of_its_project_byte_for_byte(
        self, file_name: str, content: bytes, mime: str
    ) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            _answering(answers)
            response = ForgeWriterRelay(path).upload(PROJECT, file_name, content)

        assert response.status_code == 201
        (outbound,) = seen.gitlab
        assert str(outbound.url) == UPLOADS_URL
        assert content in outbound.content
        assert f"Content-Type: {mime}".encode() in outbound.content

    def test_a_clip_larger_than_an_image_may_be_is_accepted_up_to_its_own_cap(self) -> None:
        clip = WEBM + bytes(MAX_IMAGE_BYTES)

        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            _answering(answers)
            response = ForgeWriterRelay(path).upload(PROJECT, "long.webm", clip)

        assert response.status_code == 201
        assert clip in seen.gitlab[0].content

    def test_a_clip_over_its_cap_is_refused_with_the_number_before_it_leaves_the_worker(self) -> None:
        clip = WEBM + bytes(MAX_VIDEO_BYTES)

        with (
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
            pytest.raises(ForgeWriterRefusedError, match=f"over the {MAX_VIDEO_BYTES} a video/webm upload"),
        ):
            ForgeWriterRelay(path).upload(PROJECT, "long.webm", clip)

        assert seen.socket_requests == []

    @pytest.mark.parametrize(
        ("file_name", "content"),
        [
            ("run.webm", MP4),
            ("run.mp4", WEBM),
            ("run.webm", b"not a clip"),
            ("run.mov", MP4),
            ("run.mp4", b"\x00" * 12),
        ],
    )
    def test_a_clip_with_the_wrong_magic_bytes_or_another_container_is_refused_before_gitlab(
        self, file_name: str, content: bytes
    ) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = _post_upload(path, _body_of(file_name, content))

        assert response.status_code == 403
        assert seen.gitlab == []


class TestAnUploadTheWriterRefuses:
    @pytest.mark.parametrize(
        ("file_name", "content"),
        [
            ("notes.png", b"not an image at all"),
            ("shot.png", JPEG),
            ("shot.jpg", PNG),
            ("shot.gif", b"GIF89a" + bytes(32)),
            ("shot.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
            ("shot", PNG),
            ("../shot.png", PNG),
            ("sub/shot.png", PNG),
            (".png", PNG),
            ("shot.png.html", PNG),
        ],
    )
    def test_anything_that_is_not_a_png_or_a_jpeg_with_a_plain_name_is_refused_before_gitlab(
        self, file_name: str, content: bytes
    ) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = _post_upload(path, _body_of(file_name, content))

        assert response.status_code == 403
        assert seen.gitlab == []

    def test_a_file_over_the_size_cap_is_refused_before_gitlab(self) -> None:
        too_big = PNG + bytes(MAX_IMAGE_BYTES)

        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = _post_upload(path, _body_of("big.png", too_big))

        assert response.status_code == 403
        assert "over" in response.json()["refused"]
        assert seen.gitlab == []

    def test_the_relay_refuses_a_non_image_before_it_leaves_the_worker(self) -> None:
        with (
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
            pytest.raises(ForgeWriterRefusedError, match="does not start like a PNG"),
        ):
            ForgeWriterRelay(path).upload(PROJECT, "notes.png", b"plain text")

        assert seen.socket_requests == []

    def test_a_project_the_bot_holds_no_write_token_for_is_refused(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = _post_upload(path, _body_of("login.png", PNG, project="example-group%2Fother"))

        assert response.status_code == 403
        assert "no write token" in response.json()["refused"]
        assert seen.gitlab == []

    def test_a_body_that_is_not_the_upload_shape_is_refused(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            responses = [
                _post_upload(path, {"project": PROJECT}),
                _post_upload(path, {**_body_of("login.png", PNG), "content_base64": "not base64 !!"}),
                _post_upload(path, [1, 2]),
            ]

        assert [response.status_code for response in responses] == [403, 403, 400]
        assert seen.gitlab == []

    def test_the_general_write_route_still_refuses_the_uploads_endpoint(self) -> None:
        body = {"method": "POST", "endpoint": f"projects/{PROJECT}/uploads", "payload": {"file": "x"}, "run": "run-1"}

        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = raw_write(path, body)

        assert response.status_code == 403
        assert seen.gitlab == []

    def test_every_refusal_is_in_the_ledger_and_none_counts_against_the_cap(self) -> None:
        with writer_on_socket(tokens=_store(), limits=WriteLimits(per_item_per_hour=1, per_day=300)) as (
            path,
            seen,
            answers,
        ):
            _answering(answers)
            _post_upload(path, _body_of("notes.png", b"nope"))
            _post_upload(path, _body_of("notes.png", b"nope"))
            ok = _post_upload(path, _body_of("login.png", PNG))
            recorded = seen.ledger.latest(5)

        assert ok.status_code == 200
        assert [(entry.kind, entry.status) for entry in recorded] == [
            ("upload", "refused"),
            ("upload", "refused"),
            ("upload", "landed"),
        ]
