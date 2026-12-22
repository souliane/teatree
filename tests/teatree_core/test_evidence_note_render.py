"""The posted evidence note records the run facts, test plan and captures."""

import json
import re
import tempfile
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import UploadVerification
from teatree.core.management.commands._test_plan import evidence_post, mr_post
from teatree.core.management.commands._test_plan.evidence_note import MAX_CLIPS_PER_NOTE, MAX_IMAGES_PER_NOTE, blob_url
from teatree.core.management.commands._test_plan.evidence_post import post_evidence
from teatree.core.management.commands._test_plan.evidence_request import EvidencePost
from teatree.core.models.e2e_lane_receipt import E2eLaneReceipt
from teatree.core.send_proxy import OutboundBlockedError
from teatree.types import RawAPIDict

REPO = "org/backend"
MR_URL = "https://gitlab.com/org/backend/-/merge_requests/7"
HEAD_ONE = "a" * 40
HEAD_TWO = "b" * 40
UPLOAD_ID = "0123456789abcdef0123456789abcdef"
PLAN_PATH = "test-plans/backend-7.md"
PLAN_TEXT = '# Plan\n\n- open the order form\n\n<!-- t3-e2e-data {"x":1} -->\n<!-- t3-e2e-evidence ticket=old -->\n'


class FakeHost:
    def __init__(self, *, head: str = HEAD_ONE, changed: tuple[str, ...] = ()) -> None:
        self.head = head
        self.changed = list(changed)
        self.notes: list[RawAPIDict] = []
        self.uploaded: list[str] = []
        self.updated: list[int] = []
        self.refused: dict[str, str] = {}

    def fetch_live_head_sha(self, **_named: object) -> str:
        return self.head

    def fetch_pr_changed_paths(self, **_named: object) -> list[str]:
        return self.changed

    def list_pr_comments(self, **_named: object) -> list[RawAPIDict]:
        return self.notes

    def post_pr_comment(self, *, body: str, **_named: object) -> RawAPIDict:
        note: RawAPIDict = {"id": len(self.notes) + 1, "body": body}
        self.notes.append(note)
        return note

    def update_pr_comment(self, *, comment_id: int, body: str, **_named: object) -> RawAPIDict:
        self.updated.append(comment_id)
        note = next(row for row in self.notes if row["id"] == comment_id)
        note["body"] = body
        return note

    def upload_file(self, *, filepath: str, **_named: object) -> RawAPIDict:
        if reason := self.refused.get(Path(filepath).name):
            raise OutboundBlockedError(reason)
        self.uploaded.append(filepath)
        return {"full_path": f"/-/project/1001/uploads/{UPLOAD_ID}/{Path(filepath).name}"}

    def verify_upload(self, *, upload: RawAPIDict, **_named: object) -> UploadVerification:
        name = str(upload["full_path"]).rsplit("/", 1)[1]
        return UploadVerification(ok=True, embed_url=f"/uploads/{UPLOAD_ID}/{name}")


@contextmanager
def posting_as_the_authoring_bot() -> Generator[None]:
    with ExitStack() as stack:
        stack.enter_context(patch.object(mr_post, "posted_as_its_own_authoring_bot", return_value=True))
        stack.enter_context(patch.object(mr_post, "forge_for_repo_slug", return_value="gitlab"))
        stack.enter_context(patch.object(mr_post, "route_forge_write", side_effect=lambda **kwargs: kwargs["text"]))
        stack.enter_context(patch.object(evidence_post, "pr_web_url_for_repo_slug", return_value=MR_URL))
        yield


def _captures(test: TestCase, *names: str) -> list[str]:
    folder = Path(test.enterContext(tempfile.TemporaryDirectory()))
    for name in names:
        (folder / name).write_bytes(b"capture")
    return [str(folder / name) for name in names]


def _post(host: FakeHost, **fields: object) -> dict[str, object]:
    with posting_as_the_authoring_bot():
        return post_evidence(host, EvidencePost(mr_iid=7, repo=REPO, **fields), write_out=lambda _text: None)  # type: ignore[arg-type]


class TestTheGeneratedNote(TestCase):
    def test_it_names_the_run_and_embeds_the_screenshots_and_lists_the_other_files_by_name(self) -> None:
        host = FakeHost()

        _post(
            host,
            specs=["login.spec.ts", "cart.spec.ts"],
            result="green",
            target="dev",
            files=_captures(self, "step-1.png", "step-2.jpg", "run.webm", "trace.zip"),
        )

        (note,) = host.notes
        body = str(note["body"])
        assert "Specs: `login.spec.ts`, `cart.spec.ts`" in body
        assert "Result: **green**" in body
        assert "Target: dev" in body
        assert re.search(r"Ran at: \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC", body)
        assert f"![step-1.png](/uploads/{UPLOAD_ID}/step-1.png)" in body
        assert f"![step-2.jpg](/uploads/{UPLOAD_ID}/step-2.jpg)" in body
        assert f"![run](/uploads/{UPLOAD_ID}/run.webm)" in body.splitlines()
        assert "<details><summary>Recorded files</summary>" in body
        assert "- `trace.zip`" in body
        assert "- `run.webm`" not in body

    def test_only_the_images_and_clips_are_uploaded(self) -> None:
        host = FakeHost()

        _post(host, result="green", files=_captures(self, "step-1.png", "run.webm", "trace.zip"))

        assert sorted(Path(path).name for path in host.uploaded) == ["run.webm", "step-1.png"]

    def test_the_note_names_the_head_the_forge_reports_once(self) -> None:
        host = FakeHost()

        _post(host, result="green", files=_captures(self, "step-1.png"))

        body = str(host.notes[0]["body"])
        assert body.count(f"<!-- t3-e2e-head {HEAD_ONE} -->") == 1
        assert body.count("<!-- t3-e2e-evidence ticket=org/backend!7 -->") == 1

    def test_more_than_the_cap_of_images_is_refused_before_any_upload(self) -> None:
        host = FakeHost()
        files = _captures(self, *(f"step-{number}.png" for number in range(MAX_IMAGES_PER_NOTE + 1)))

        with pytest.raises(OutboundBlockedError, match="at most"):
            _post(host, result="green", files=files)

        assert (host.uploaded, host.notes) == ([], [])

    def test_a_caller_text_comes_after_the_run_facts(self) -> None:
        host = FakeHost()

        _post(host, result="green", body="checked the tenant switch by hand")

        body = str(host.notes[0]["body"])
        assert body.index("Result: **green**") < body.index("checked the tenant switch by hand")


class TestTheClipInTheNote(TestCase):
    def clip(self, size: int) -> str:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "run.webm"
        path.write_bytes(b"\x1a\x45\xdf\xa3" + bytes(size - 4))
        return str(path)

    def test_a_clip_that_is_refused_is_listed_with_its_size_and_the_reason_and_the_note_still_posts(self) -> None:
        host = FakeHost()
        host.refused["run.webm"] = "run.webm is 11000000 bytes, over the 10485760 a video/webm upload may carry"

        _post(host, result="green", files=[*_captures(self, "step-1.png"), self.clip(2048)])

        body = str(host.notes[0]["body"])
        assert "- `run.webm` (2048 bytes): not embedded, run.webm is 11000000 bytes, over the 10485760" in body
        assert f"![step-1.png](/uploads/{UPLOAD_ID}/step-1.png)" in body
        assert "![run]" not in body

    def test_a_clip_that_is_embedded_is_not_listed_among_the_recorded_files(self) -> None:
        host = FakeHost()

        _post(host, result="green", files=[self.clip(2048)])

        body = str(host.notes[0]["body"])
        assert f"![run](/uploads/{UPLOAD_ID}/run.webm)" in body.splitlines()
        assert "Recorded files" not in body

    def test_clips_past_the_cap_of_a_note_are_listed_not_dropped(self) -> None:
        host = FakeHost()

        _post(
            host,
            result="green",
            files=_captures(self, *(f"clip-{number}.webm" for number in range(MAX_CLIPS_PER_NOTE + 1))),
        )

        body = str(host.notes[0]["body"])
        assert len(host.uploaded) == MAX_CLIPS_PER_NOTE
        assert f"- `clip-{MAX_CLIPS_PER_NOTE}.webm`" in body
        assert f"a note carries at most {MAX_CLIPS_PER_NOTE} clips" in body

    def test_a_clip_alone_still_makes_the_note_the_generated_one(self) -> None:
        host = FakeHost()

        _post(host, files=[self.clip(2048)])

        assert "Ran at:" in str(host.notes[0]["body"])


class TestTheRunFile(TestCase):
    def test_a_caller_written_run_file_cannot_attest_a_lane(self) -> None:
        host = FakeHost()
        run = self._lane_file("login")
        facts = json.loads(run.read_text())
        E2eLaneReceipt.objects.filter(pk=facts["receipt_id"]).delete()

        with pytest.raises(OutboundBlockedError):
            _post(host, files=[str(run)])
        assert host.notes == []

    def test_a_run_before_a_spec_change_cannot_be_posted_at_the_new_head(self) -> None:
        host = FakeHost(head=HEAD_TWO)
        run = self._lane_file("login", head_sha=HEAD_ONE)

        with pytest.raises(OutboundBlockedError):
            _post(host, files=[str(run)])
        assert host.notes == []

    def test_a_run_in_another_repository_cannot_be_posted_here(self) -> None:
        host = FakeHost()
        run = self._lane_file("login", repo="org/other")

        with pytest.raises(OutboundBlockedError):
            _post(host, files=[str(run)])
        assert host.notes == []

    def test_a_lane_receipt_cannot_borrow_a_target_from_a_companion(self) -> None:
        host = FakeHost()
        run = self._lane_file("login")
        facts = json.loads(run.read_text())
        del facts["target"]
        run.write_text(json.dumps(facts))
        companion = run.with_name("companion.evidence.json")
        companion.write_text(json.dumps({"specs": ["e2e/login.spec.ts"], "target": "qa"}))

        with pytest.raises(OutboundBlockedError):
            _post(host, files=[str(run), str(companion)])
        assert host.notes == []

    def test_successive_runs_keep_their_own_published_evidence(self) -> None:
        host = FakeHost()
        first = _post(host, files=[str(self._lane_file("login"))])
        second = _post(host, files=[str(self._lane_file("checkout"))])

        assert first["posted_url"] != second["posted_url"]
        assert "e2e/login.spec.ts" in str(host.notes[0]["body"])
        assert "e2e/checkout.spec.ts" in str(host.notes[1]["body"])

    def _lane_file(self, name: str, *, head_sha: str = HEAD_ONE, repo: str = REPO) -> Path:
        run = Path(self.enterContext(tempfile.TemporaryDirectory())) / "lane.evidence.json"
        receipt = E2eLaneReceipt.objects.create(
            host="gitlab.com",
            repo=repo,
            head_sha=head_sha,
            spec=f"e2e/{name}.spec.ts",
            lane=name,
            target="qa",
            tenant="widget",
            result="green",
        )
        run.write_text(json.dumps(receipt.payload()))
        return run

    def test_a_run_file_among_the_files_gives_the_facts_and_is_neither_uploaded_nor_listed(self) -> None:
        host = FakeHost(changed=(PLAN_PATH,))
        run = Path(self.enterContext(tempfile.TemporaryDirectory())) / "login.evidence.json"
        run.write_text(
            json.dumps(
                {
                    "specs": ["login.spec.ts"],
                    "result": "green",
                    "target": "dev",
                    "tenant": "tenanta",
                    "plan_file": PLAN_PATH,
                }
            )
        )

        _post(host, files=[*_captures(self, "step-1.png", "trace.zip"), str(run)])

        body = str(host.notes[0]["body"])
        assert "Specs: `login.spec.ts`" in body
        assert "Result: **green**" in body
        assert "Tenant: tenanta" in body
        assert "Target: dev" in body
        assert f"Test plan: https://gitlab.com/org/backend/-/blob/{HEAD_ONE}/{PLAN_PATH}" in body
        assert [Path(path).name for path in host.uploaded] == ["step-1.png"]
        assert "evidence.json" not in body

    def test_a_lane_receipt_cannot_lend_its_lane_to_another_run_file(self) -> None:
        host = FakeHost()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        lane = root / "checkout.evidence.json"
        lane.write_text(json.dumps({"lane": "checkout", "specs": ["one.spec.ts"], "result": "red"}))
        other = root / "other.evidence.json"
        other.write_text(json.dumps({"specs": ["two.spec.ts"], "result": "green"}))
        with pytest.raises(OutboundBlockedError):
            _post(host, files=[str(lane), str(other)])
        assert host.notes == []

    def test_a_run_file_that_is_not_json_refuses_the_post(self) -> None:
        host = FakeHost()
        run = Path(self.enterContext(tempfile.TemporaryDirectory())) / "login.evidence.json"
        run.write_text("not json")

        with pytest.raises(OutboundBlockedError, match="cannot be read as JSON"):
            _post(host, files=[str(run)])

        assert host.notes == []


class TestThePlanInTheNote(TestCase):
    def test_a_plan_the_merge_request_carries_is_linked_at_the_head_and_not_inlined(self) -> None:
        host = FakeHost(changed=(PLAN_PATH, "src/a.py"))

        _post(host, result="green", plan_file=PLAN_PATH)

        body = str(host.notes[0]["body"])
        assert f"Test plan: https://gitlab.com/org/backend/-/blob/{HEAD_ONE}/{PLAN_PATH}" in body
        assert "<summary>Test plan</summary>" not in body

    def test_a_plan_outside_the_diff_is_shown_in_full_in_a_collapsed_block_without_hidden_markers(self) -> None:
        host = FakeHost(changed=("src/a.py",))
        plan = Path(self.enterContext(tempfile.TemporaryDirectory())) / "plan.md"
        plan.write_text(PLAN_TEXT)

        _post(host, result="green", plan_file=str(plan))

        body = str(host.notes[0]["body"])
        assert "<details><summary>Test plan</summary>" in body
        assert "- open the order form" in body
        assert "t3-e2e-data" not in body
        assert "ticket=old" not in body
        assert body.count("t3-e2e-evidence") == 1

    def test_a_plan_that_is_neither_in_the_diff_nor_readable_is_refused_and_nothing_is_posted(self) -> None:
        host = FakeHost(changed=("src/a.py",))

        with pytest.raises(OutboundBlockedError, match="cannot be read"):
            _post(host, result="green", plan_file="/nowhere/plan.md")

        assert host.notes == []

    def test_a_forge_that_cannot_list_the_changed_files_falls_back_to_the_full_text(self) -> None:
        host = FakeHost()
        plan = Path(self.enterContext(tempfile.TemporaryDirectory())) / "plan.md"
        plan.write_text("# Plan\n")

        with patch.object(host, "fetch_pr_changed_paths", side_effect=RuntimeError("forge down")):
            _post(host, result="green", plan_file=str(plan))

        assert "<summary>Test plan</summary>" in str(host.notes[0]["body"])


@pytest.mark.parametrize(
    ("mr_url", "expected"),
    [
        ("https://gitlab.com/org/backend/-/merge_requests/7", f"https://gitlab.com/org/backend/-/blob/{HEAD_ONE}/p.md"),
        ("https://github.com/org/backend/pull/7", f"https://github.com/org/backend/blob/{HEAD_ONE}/p.md"),
        ("https://example.com/other/7", ""),
    ],
)
def test_the_file_link_follows_the_host_of_the_merge_request(mr_url: str, expected: str) -> None:
    assert blob_url(mr_url, HEAD_ONE, "p.md") == expected


class TestANewHead(TestCase):
    def test_it_rewrites_the_same_note_in_place_and_names_only_the_new_head(self) -> None:
        host = FakeHost(head=HEAD_ONE)
        _post(host, result="red", files=_captures(self, "step-1.png"))

        host.head = HEAD_TWO
        _post(host, result="green", files=_captures(self, "step-1.png"))

        (note,) = host.notes
        body = str(note["body"])
        assert host.updated == [1]
        assert HEAD_TWO in body
        assert HEAD_ONE not in body
        assert "Result: **green**" in body

    def test_a_plain_post_without_the_new_options_keeps_its_text_and_head(self) -> None:
        host = FakeHost()

        _post(host, body="proof")

        body = str(host.notes[0]["body"])
        assert "Ran at:" not in body
        assert "proof" in body
        assert HEAD_ONE in body
