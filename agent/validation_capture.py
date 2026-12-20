"""Opt-in, job-scoped validation checkpoints. Never used as an analysis input."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

from pydantic_core import to_jsonable_python

from .notice_loader import BID_DEADLINE_LOCATION
from .trace_schema import JOB_ID
from .tracing import _private_directory, write_json
from .validation import READ_POLICY, ValidationIssue, diagnostics

ROOT = Path(__file__).resolve().parent / ".local" / "validation-replay"
RETENTION_SECONDS = 7 * 24 * 60 * 60
logger = logging.getLogger(__name__)
_current = ContextVar("validation_capture", default=None)
_replayed = ContextVar("replayed_checks", default=None)


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


def code_version() -> str:
    folder = Path(__file__).resolve().parent
    return digest({path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in folder.glob("*.py")})


def _expire(root: Path) -> None:
    """Remove only expired manifests from the namespace this module owns."""
    cutoff = time.time() - RETENTION_SECONDS
    for run in root.iterdir():
        if run.is_symlink() or not run.is_dir():
            continue
        try:
            if str(UUID(run.name)) != run.name:
                continue
        except ValueError:
            continue
        for job in run.iterdir():
            if not JOB_ID.fullmatch(job.name) or job.is_symlink() or not job.is_dir():
                continue
            path = job / "manifest.json"
            if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                if not any(job.iterdir()):
                    job.rmdir()
        if run.stat().st_mtime < cutoff and not any(run.iterdir()):
            run.rmdir()


def _start(analysis_id, request):
    if not JOB_ID.fullmatch(analysis_id):
        raise ValueError
    supplied_id = os.environ.get("BIDPATCH_VALIDATION_RUN_ID")
    run = str(UUID(supplied_id) if supplied_id is not None else uuid4())
    ROOT.parent.mkdir(mode=0o700, exist_ok=True)
    if ROOT.parent.is_symlink():
        raise PermissionError
    _private_directory(ROOT)
    _expire(ROOT)
    _private_directory(ROOT / run)
    directory = ROOT / run / analysis_id
    directory.mkdir(mode=0o700)
    return Capture(directory / "manifest.json", {
        "schemaVersion": 1, "runId": run, "analysisId": analysis_id, "request": request.model_dump(mode="json"),
        "validatorVersion": code_version(), "readPolicy": READ_POLICY, "validation": {},
    })


@contextmanager
def capture_job(analysis_id, request):
    capture = None
    if os.environ.get("BIDPATCH_VALIDATION_CAPTURE") == "1":
        try:
            capture = _start(analysis_id, request)
        except Exception:
            logger.warning("validation_replay_unavailable stage=start")
    token = _current.set(capture)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def _checkpoint(stage):
    capture = _current.get()
    try:
        yield capture
        if capture:
            capture.save()
    except Exception:
        # A partial capture cannot be advertised as replayable. Never retry analysis.
        _current.set(None)
        logger.warning("validation_replay_unavailable stage=%s", stage)


def block_map(reader):
    """Keep original offsets and extraction flags even when tool text omits them."""
    return {
        f"B{number}.{index}": {
            "documentId": document.document_id, "location": block.locator, "original": block.original_locator,
            "start": block.start_offset, "end": block.end_offset, "sha256": digest(block.text),
            "partial": block.has_unreadable_content, "inlineGap": block.has_inline_gap,
        }
        for number, document in enumerate(reader.documents.values(), 1)
        for index, block in enumerate(document.blocks, 1)
    }


def previous_blocks(checklist):
    if checklist is not None:
        for i, item in enumerate(checklist.items, 1):
            for j, ref in enumerate(item.evidence, 1):
                yield f"P{i}.{j}", item.id, ref


def validation_outcome(failure):
    if failure is None:
        return {"passed": True}
    outcome = {"passed": False, **diagnostics(failure)}
    if isinstance(failure, ValidationIssue) and failure.checks is not None:
        outcome["checks"] = to_jsonable_python(failure.checks)
    return outcome


def _location(ref):
    if "documentId" in ref:
        return ref["documentId"], ref["location"]
    return ref["noticeVersionId"], ref["attachmentId"], ref["location"]


@dataclass
class Capture:
    path: Path
    data: dict
    texts: dict = field(default_factory=dict)
    by_location: dict = field(default_factory=dict)
    by_text: dict = field(default_factory=dict)

    def save(self):
        write_json(self.path, {"sha256": digest(self.data), "capture": self.data})

    def pack(self, value):
        """Exact excerpts are spans. Keep non-verbatim model text only inside private QA."""
        if isinstance(value, list):
            return [self.pack(item) for item in value]
        if not isinstance(value, dict):
            return value
        row = {key: self.pack(item) for key, item in value.items()}
        # Models can copy a whole paragraph into a condition or explanation.
        for name in ("criteria", "summary", "reason", "title", "nextAction", "applicability", "submissionMethod"):
            original = row.get(name)
            if isinstance(original, str) and original in self.by_text:
                row[name] = {"block": self.by_text[original], "start": 0, "end": len(original)}
        if isinstance(row.get("excerpt"), str):
            key = row["blockId"] if "blockId" in row else self.by_location.get(_location(row))
            text = self.texts.get(key, "")
            start = text.find(row["excerpt"])
            if start >= 0 and row["excerpt"]:
                row["excerpt"] = {"block": key, "start": start, "end": start + len(row["excerpt"])}
        return row

    def add_inputs(self, inputs, reader):
        request = self.data["request"]
        review = request["type"] == "DOCUMENT_REVIEW"
        manifest = os.environ.get("BIDPATCH_REVIEW_MANIFEST" if review else "BIDPATCH_NOTICE_MANIFEST")
        root = os.environ.get("BIDPATCH_DOCUMENT_ROOT")
        local = os.environ.get("BIDPATCH_INPUT_SOURCE", "manifest") == "manifest"
        if not local:
            manifest = None
        if manifest:
            self.data["sourceManifest"] = str(Path(manifest).resolve())
            root = root or Path(manifest).parent
        if root:
            self.data["documentRoot"] = str(Path(root).resolve())
        fixture = os.environ.get("BIDPATCH_REVISION_FIXTURE")
        if local and request["type"] == "REVISION" and not manifest and fixture:
            self.data["fixture"] = {"path": str(Path(fixture).resolve()),
                                    "sha256": hashlib.sha256(Path(fixture).read_bytes()).hexdigest()}
        checklist = inputs.checklist if review else getattr(inputs, "previousChecklist", None)
        if checklist is not None:
            self.data["checklist"] = {
                "sha256": digest(checklist.model_dump(mode="json")),
                "owners": {key: owner for key, owner, _ in previous_blocks(checklist)},
            }
            for key, _, ref in previous_blocks(checklist):
                self.texts[key] = ref.excerpt
                self.by_location[_location(ref.model_dump())] = key
        if not review:
            self.data["notice"] = inputs.model_dump(mode="json", exclude={"previousChecklist", "previous", "current"})
            for name in ("previous", "current"):
                if hasattr(inputs, name):
                    self.data["notice"][name] = getattr(inputs, name).model_dump(exclude={"documents"})
        documents = []
        for number, (key, doc) in enumerate(reader.documents.items(), 1):
            source = "submission" if review else key[0]
            meta = {"source": source, "id": doc.document_id, "name": doc.name,
                    "storageKey": doc.storage_key, "sha256": doc.content_sha256}
            if not review:
                version = request["fromVersionId"] if source == "previous" else request.get(
                    "noticeVersionId", request.get("toVersionId"))
            for index, block in enumerate(doc.blocks, 1):
                ident = f"B{number}.{index}"
                if not review and block.locator == BID_DEADLINE_LOCATION:
                    meta["officialDeadline"] = block.text
                loc = ((doc.document_id, block.locator) if review else
                       (version, inputs.attachments[doc.document_id], block.locator))
                self.by_location[loc] = ident
                self.texts[ident] = block.text
            documents.append(meta)
        self.by_text = {text: ident for ident, text in self.texts.items()}
        self.data.update(documents=documents, pageBlocks=reader.page_blocks, blocks=block_map(reader))


def capture_inputs(inputs, reader):
    with _checkpoint("inputs") as capture:
        if capture:
            capture.add_inputs(inputs, reader)


def capture_draft(structured, reader, previous_ids=()):
    with _checkpoint("draft") as capture:
        if capture:
            # Copy only the expected schema. Never serialize the surrounding graph state.
            from .evidence import InitialDraft, ReviewDraft, RevisionDraft
            model = {"INITIAL_CHECKLIST": InitialDraft, "DOCUMENT_REVIEW": ReviewDraft,
                     "REVISION": RevisionDraft}[capture.data["request"]["type"]]
            draft = model.model_validate(structured).model_dump(mode="json")
            capture.data.update(draft=capture.pack(draft), readBlocks=list(reader.read_blocks),
                                previousRead=sorted(previous_ids), checklistRead=getattr(reader, "checklist_read", False))


def capture_repair(response):
    with _checkpoint("repair") as capture:
        if capture:
            capture.data["repair"] = capture.pack(response.model_dump(mode="json"))


def capture_result(result, *, bindings=None, empty_reason=None):
    with _checkpoint("result") as capture:
        if capture:
            capture.data["final"] = capture.pack(to_jsonable_python({
                "result": result, "bindings": bindings, "emptyReason": empty_reason,
            }))


@contextmanager
def replay_checks():
    """Collect only validation checks, with capture disabled even for a nested replay."""
    checks = {}
    capture_token = _current.set(None)
    token = _replayed.set(checks)
    try:
        yield checks
    finally:
        _replayed.reset(token)
        _current.reset(capture_token)


def capture_checks(checks):
    replay = _replayed.get()
    if replay is not None:
        replay["checks"] = to_jsonable_python(checks)
    with _checkpoint("checks") as capture:
        if capture:
            capture.data["checks"] = to_jsonable_python(checks)


def capture_validation(stage, failure):
    with _checkpoint(stage) as capture:
        if capture:
            capture.data["validation"][stage] = validation_outcome(failure)


def capture_response(output):
    with _checkpoint("response") as capture:
        if capture:
            capture.data["responseSha256"] = digest(output)
