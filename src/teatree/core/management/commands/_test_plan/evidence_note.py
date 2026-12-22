"""The generated body of the evidence note: specs, result, target, run time, the test plan and the recorded files."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx

from teatree.core.backend_protocols import CodeHostBackend, changed_paths_unavailable
from teatree.core.management.commands._test_plan.mr_post import NotePictures, TestPlanMediaError
from teatree.core.modelkit.gate_verdict import guarded_read
from teatree.core.models.e2e_lane_receipt import E2eLaneReceipt
from teatree.core.send_proxy import OutboundBlockedError
from teatree.utils.media import MediaKind, media_kind
from teatree.visibility import marker_pattern

__all__ = [
    "MAX_CLIPS_PER_NOTE",
    "MAX_IMAGES_PER_NOTE",
    "ClipEmbeds",
    "EvidenceFacts",
    "PlanSource",
    "SplitFiles",
    "blob_url",
    "embed_clips",
    "plan_section",
    "render_evidence_body",
    "split_files",
]

MAX_IMAGES_PER_NOTE = 8
MAX_CLIPS_PER_NOTE = 2
RUN_FILE_SUFFIX = ".evidence.json"

_HIDDEN_MARKER = re.compile(rf"<!--\s*{marker_pattern('e2e')}-[a-z]+\b.*?-->", re.DOTALL)


def write_lane_receipt(receipt: E2eLaneReceipt, directory: str) -> Path:
    path = Path(directory) / f"lane{RUN_FILE_SUFFIX}"
    path.write_text(json.dumps(receipt.payload()), encoding="utf-8")
    return path


def read_run_file(path: str) -> Mapping[str, object]:
    try:
        facts = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        msg = f"the run file {path} cannot be read as JSON"
        raise OutboundBlockedError(msg) from exc
    if not isinstance(facts, dict):
        msg = f"the run file {path} is not a JSON object"
        raise OutboundBlockedError(msg)
    return facts


@dataclass(frozen=True, slots=True)
class SplitFiles:
    images: list[str]
    clips: list[str]
    other: list[str]


@dataclass(frozen=True, slots=True)
class ClipEmbeds:
    embeds: list[str] = field(default_factory=list)
    not_embedded: list[str] = field(default_factory=list)


def split_files(files: list[str]) -> SplitFiles:
    """The images and clips to embed, and the names of every other recorded file, which are listed, never uploaded."""
    images = [name for name in files if media_kind(name) is MediaKind.IMAGE]
    if len(images) > MAX_IMAGES_PER_NOTE:
        msg = f"{len(images)} images were given and one note carries at most {MAX_IMAGES_PER_NOTE}"
        raise OutboundBlockedError(msg)
    clips = [name for name in files if media_kind(name) is MediaKind.VIDEO]
    other = [Path(name).name for name in files if media_kind(name) not in {MediaKind.IMAGE, MediaKind.VIDEO}]
    return SplitFiles(images, clips, other)


def _size_of(path: Path) -> str:
    try:
        return f"{path.stat().st_size} bytes"
    except OSError:
        return "size unknown"


def embed_clips(pictures: NotePictures, clips: list[str]) -> ClipEmbeds:
    """Upload each clip and embed it; one that is over the cap or refused is listed with its size and the reason."""
    embeds: list[str] = []
    not_embedded: list[str] = []
    for filepath in clips:
        path = Path(filepath)
        listed = f"`{path.name}` ({_size_of(path)})"
        if len(embeds) >= MAX_CLIPS_PER_NOTE:
            not_embedded.append(f"{listed}: not embedded, a note carries at most {MAX_CLIPS_PER_NOTE} clips")
            continue
        try:
            embeds.append(pictures.embed(filepath, label=path.stem))
        except (OutboundBlockedError, httpx.HTTPError, TestPlanMediaError, OSError) as refusal:
            not_embedded.append(f"{listed}: not embedded, {refusal}")
    return ClipEmbeds(embeds, not_embedded)


def blob_url(mr_url: str, head: str, path: str) -> str:
    project, found, _ = mr_url.partition("/-/merge_requests/")
    if found:
        return f"{project}/-/blob/{head}/{path}"
    project, found, _ = mr_url.partition("/pull/")
    return f"{project}/blob/{head}/{path}" if found else ""


def _plan_text(plan_file: str) -> str:
    try:
        text = Path(plan_file).read_text(encoding="utf-8")
    except OSError as exc:
        msg = f"the test plan {plan_file} is not in the merge request and cannot be read, so it cannot be shown"
        raise OutboundBlockedError(msg) from exc
    return _HIDDEN_MARKER.sub("", text).strip()


@dataclass(frozen=True, slots=True)
class PlanSource:
    repo: str
    mr_iid: int
    mr_url: str
    head: str
    plan_file: str


@dataclass(frozen=True, slots=True)
class EvidenceFacts:
    specs: list[str]
    result: str
    target: str
    ran_at: datetime
    tenant: str = ""
    needs: str = ""
    lane: str = ""


def plan_section(host: CodeHostBackend, source: PlanSource) -> str:
    """The plan as a link to its file at the head when the merge request carries it, else its full text, collapsed."""
    path = source.plan_file.strip().removeprefix("./")
    changed = guarded_read(
        "the changed files of the MR",
        lambda: host.fetch_pr_changed_paths(slug=source.repo, pr_id=source.mr_iid),
        neutral=[],
    ).value
    link = blob_url(source.mr_url, source.head, path)
    if link and path in changed and not changed_paths_unavailable(changed):
        return f"Test plan: {link}"
    return f"<details><summary>Test plan</summary>\n\n{_plan_text(source.plan_file)}\n\n</details>"


def render_evidence_body(
    facts: EvidenceFacts, *, plan: str, other_files: list[str], notes: str, clips: ClipEmbeds | None = None
) -> str:
    lines = [
        f"Specs: {', '.join(f'`{spec}`' for spec in facts.specs)}" if facts.specs else "",
        f"Result: **{facts.result}**" if facts.result else "",
        f"Tenant: {facts.tenant}" if facts.tenant else "",
        f"Target: {facts.target}" if facts.target else "",
        f"Lane: {facts.lane}" if facts.lane else "",
        f"Needs: {facts.needs}" if facts.needs else "",
        f"Ran at: {facts.ran_at:%Y-%m-%d %H:%M} UTC",
    ]
    clips = clips or ClipEmbeds()
    listed = [f"`{name}`" for name in other_files] + clips.not_embedded
    recorded = "\n".join(f"- {line}" for line in listed)
    parts = [
        "\n".join(line for line in lines if line),
        plan,
        *clips.embeds,
        f"<details><summary>Recorded files</summary>\n\n{recorded}\n\n</details>" if listed else "",
        notes,
    ]
    return "\n\n".join(part for part in parts if part)
