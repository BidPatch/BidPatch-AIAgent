"""Re-run one private checkpoint against hash-verified local originals, with no graph or DB."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import TypeAdapter

from . import initial_checklist, review, revision
from .analysis import Document, DocumentBlock, DocumentReader
from .contracts import AnalysisJobRequest, DocumentEvidence, RESULT_MODELS, StoredChecklist
from .deadline_binding import DeadlineBinding
from .document_parser import parse_document
from .evidence import (
    Corrections, EmptyReason, InitialDraft, ReadBlock, ReviewDraft, RevisionDraft,
    deadline_bindings, notice_blocks, resolve_evidence,
)
from .notice_loader import (
    BID_DEADLINE_LOCATION, InitialChecklistDocuments, NoticeFile, NoticeInputError,
    RevisionDocuments, inferred_file_name, load_initial_checklist_documents, load_revision_documents, read_original,
)
from .review_loader import ReviewInput, ReviewInputError, load_review_input
from .revision_items import expand_carried
from .trace_schema import JOB_ID
from .tracing import bind_trace, write_json, write_private
from .validation import READ_POLICY
from .validation_capture import (
    block_map, code_version, digest, previous_blocks, replay_checks, validation_outcome,
)


_guard = ContextVar("bidpatch_replay_guard", default=None)


@cache
def _install_guard():
    # Python audit hooks are process-wide and cannot be removed. Register once,
    # remaining inert outside a replay so concurrent API/worker calls are unaffected.
    def audit(event, _args):
        state = _guard.get()
        if state is None:
            return
        if event == "bidpatch.replay.probe":
            state["active"] = True
        elif event.startswith(("socket.", "smtplib.", "http.client.", "urllib.")) or event in {
            "subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.spawn", "sqlite3.connect",
        }:
            state["blocked"] = True
            raise PermissionError("오프라인 검증 중 외부 접근이 차단되었습니다.")

    sys.addaudithook(audit)


@contextmanager
def _offline():
    _install_guard()
    state = {}
    token = _guard.set(state)
    try:
        sys.audit("bidpatch.replay.probe")
        _require(state.get("active"), "OFFLINE_GUARD_UNAVAILABLE")
        yield
    finally:
        _guard.reset(token)
        if state.get("blocked"):
            # A parser or SDK may have swallowed the first exception.
            raise Unavailable("EXTERNAL_ACCESS_BLOCKED") from None


class Unavailable(Exception):
    """A missing prerequisite is neither acceptance nor a validator rejection."""


def _require(ok, code):
    if not ok:
        raise Unavailable(code)


def _read_capture(path):
    _require(not path.is_symlink() and path.is_file() and not path.stat().st_mode & 0o077, "CAPTURE_UNAVAILABLE")
    envelope = json.loads(path.read_bytes())
    data = envelope["capture"]
    _require(envelope["sha256"] == digest(data), "CAPTURE_HASH_MISMATCH")
    _require(data["schemaVersion"] == 1 and data["readPolicy"] == READ_POLICY
             and JOB_ID.fullmatch(data["analysisId"]) and str(UUID(data["runId"])) == data["runId"],
             "CAPTURE_VERSION_MISMATCH")
    return data


def _load_local(data, request, root, checklist_path):
    """MySQL-backed jobs can be rechecked with pinned files and an offline checklist export."""
    if "fixture" in data:
        saved = data["fixture"]
        fixture = Path(saved["path"])
        _require(hashlib.sha256(fixture.read_bytes()).hexdigest() == saved["sha256"], "DOCUMENT_HASH_MISMATCH")
        return revision._load_fixture(request, fixture)
    if "sourceManifest" in data and checklist_path is None:
        load = {"INITIAL_CHECKLIST": load_initial_checklist_documents, "REVISION": load_revision_documents,
                "DOCUMENT_REVIEW": load_review_input}[request.type]
        return load(request, manifest_path=data["sourceManifest"], document_root=root)
    _require(root is not None, "ORIGINAL_UNAVAILABLE")
    checklist = None
    if "checklist" in data:
        _require(checklist_path is not None, "CHECKLIST_UNAVAILABLE")
        checklist = StoredChecklist.model_validate_json(checklist_path.read_bytes())
    grouped = {"previous": [], "current": [], "submission": []}
    for meta in data["documents"]:
        _require(meta["sha256"] and meta["storageKey"], "ORIGINAL_UNAVAILABLE")
        file = NoticeFile(id=meta["id"], file_name=meta["name"], storage_key=meta["storageKey"],
                          content_sha256=meta["sha256"])
        raw = read_original(root, file)
        name = inferred_file_name(file.file_name, raw) if not Path(file.file_name).suffix else file.file_name
        blocks = parse_document(raw, name, require_pdf_text_on_content_pages=True)
        if "officialDeadline" in meta:
            blocks.append(DocumentBlock(locator=BID_DEADLINE_LOCATION, text=meta["officialDeadline"]))
        grouped[meta["source"]].append(Document(
            document_id=file.id, name=file.file_name, blocks=blocks,
        ).pin_source(file.storage_key, file.content_sha256))
    if request.type == "DOCUMENT_REVIEW":
        _require(checklist is not None, "CHECKLIST_UNAVAILABLE")
        return ReviewInput(review_id=request.reviewId, checklist=checklist, documents=grouped["submission"])
    notice = dict(data["notice"])
    for key in ("previous", "current"):
        if key in notice:
            notice[key] = {**notice[key], "documents": grouped[key]}
    if request.type == "REVISION":
        return RevisionDocuments(**notice, previousChecklist=checklist)
    return InitialChecklistDocuments(**notice)


def _restore(data, root, checklist_path):
    request = TypeAdapter(AnalysisJobRequest).validate_python(data["request"])
    if root is None and data.get("documentRoot"):
        root = Path(data["documentRoot"])
    inputs = _load_local(data, request, root, checklist_path)
    is_review = request.type == "DOCUMENT_REVIEW"
    _require(type(data["checklistRead"]) is bool and isinstance(data["readBlocks"], list)
             and isinstance(data["previousRead"], list), "READ_MAP_MISMATCH")
    for name, value in data["request"].items():
        if name != "type":
            actual = inputs.review_id if name == "reviewId" else getattr(inputs, name)
            _require(value == actual, "SOURCE_MISMATCH")
    if is_review:
        reader = review.ReviewReader(inputs, page_blocks=data["pageBlocks"])
        reader.checklist_read = data["checklistRead"]
        checklist = inputs.checklist
    else:
        snapshots = {key: getattr(inputs, key) for key in ("previous", "current") if key in data["notice"]}
        reader = DocumentReader(snapshots, page_blocks=data["pageBlocks"])
        checklist = getattr(inputs, "previousChecklist", None)
        for name, value in data["notice"].items():
            actual = (snapshots[name].model_dump(exclude={"documents"}) if name in snapshots
                      else getattr(inputs, name))
            _require(value == actual, "SOURCE_MISMATCH")
    _require((checklist is not None) == ("checklist" in data), "CHECKLIST_UNAVAILABLE")
    if checklist is not None:
        owners = {key: owner for key, owner, _ in previous_blocks(checklist)}
        _require(owners == data["checklist"]["owners"]
                 and digest(checklist.model_dump(mode="json")) == data["checklist"]["sha256"], "CHECKLIST_MISMATCH")
        _require(set(data["previousRead"]) <= {item.id for item in checklist.items}, "PREVIOUS_ITEM_UNREAD")
    _require(len(data["documents"]) == len(reader.documents), "SOURCE_MISMATCH")
    prepared = {}
    for number, ((key, doc), meta) in enumerate(zip(reader.documents.items(), data["documents"], strict=True), 1):
        source = "submission" if is_review else key[0]
        _require((doc.document_id, doc.name, doc.storage_key, source) ==
                 (meta["id"], meta["name"], meta["storageKey"], meta["source"]), "SOURCE_MISMATCH")
        if "fixture" not in data:
            _require(doc.content_sha256 and doc.content_sha256 == meta["sha256"], "DOCUMENT_HASH_MISMATCH")
        for index, block in enumerate(doc.blocks, 1):
            location = (doc.document_id, block.locator)
            prepared[f"B{number}.{index}"] = (location if is_review else (source, *location), block)
    # No assumption that all pages were read, or that page order matched source order.
    _require(digest(block_map(reader)) == digest(data["blocks"]), "BLOCK_MAP_MISMATCH")
    for ident in data["readBlocks"]:
        _require(ident in prepared and ident not in reader.read_blocks, "READ_MAP_MISMATCH")
        key, block = prepared[ident]
        reader.read_blocks[ident] = key
        reader.read_text[key] = block.text
        reader.read_details[key] = block
    texts = {ident: block.text for ident, (_, block) in prepared.items()}
    texts.update({ident: ref.excerpt for ident, _, ref in previous_blocks(checklist)})
    return request.type, inputs, reader, texts


def _unpack(value, texts):
    if isinstance(value, list):
        return [_unpack(item, texts) for item in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"block", "start", "end"}:
        text = texts[value["block"]]
        start, end = value["start"], value["end"]
        _require(type(start) is int and type(end) is int and 0 <= start < end <= len(text), "QUOTE_RANGE_MISMATCH")
        return text[start:end]
    return {key: _unpack(item, texts) for key, item in value.items()}


def _prepare_draft(kind, inputs, reader, data, texts):
    raw = _unpack(data["draft"], texts)
    review_items = None
    if kind == "DOCUMENT_REVIEW":
        draft = ReviewDraft.model_validate(raw)
        review._validate_input(draft, inputs, reader)
        review_items = {item.id: item for item in inputs.checklist.items}
        blocks = {
            ident: ReadBlock("submission", DocumentEvidence(
                documentId=key[0], location=key[1], excerpt=reader.read_text[key],
            ), block=reader.read_details[key]) for ident, key in reader.read_blocks.items()
        }
    elif kind == "INITIAL_CHECKLIST":
        draft = InitialDraft.model_validate(raw)
        initial_checklist._validate_input(draft, inputs, reader)
        blocks = notice_blocks(reader, {"current": inputs.noticeVersionId}, inputs.attachments)
    else:
        draft = RevisionDraft.model_validate(raw)
        previous = set(data["previousRead"])
        revision._validate_input(draft, inputs, reader, previous)
        stored = {ident: ReadBlock("stored", ref, owner=owner)
                  for ident, owner, ref in previous_blocks(inputs.previousChecklist) if owner in previous}
        draft = expand_carried(draft, inputs.previousChecklist, stored)
        versions = {"previous": inputs.fromVersionId, "current": inputs.toVersionId}
        blocks = notice_blocks(reader, versions, inputs.attachments) | stored
    return draft, blocks, review_items


def _resolve_draft(draft, blocks, review_items, *, data, texts):
    def repair(_model, _prompt):
        _require("repair" in data, "REPAIR_REQUIRED")
        return Corrections.model_validate(_unpack(data["repair"], texts))

    result = resolve_evidence(draft, blocks, "offline", review_items=review_items, repair=repair)
    return {"result": result, "bindings": None if review_items is not None else deadline_bindings(draft),
            "emptyReason": getattr(draft, "emptyReason", None)}


def _validate(kind, inputs, reader, previous, final):
    result = RESULT_MODELS[kind].model_validate(final["result"])
    if kind == "DOCUMENT_REVIEW":
        return review._validate_result(result, inputs, reader)
    bindings = TypeAdapter(dict[int, DeadlineBinding] | None).validate_python(final["bindings"])
    if kind == "REVISION":
        return revision._validate_result(result, inputs, reader, read_previous_item_ids=previous, bindings=bindings)
    empty = TypeAdapter(EmptyReason | None).validate_python(final["emptyReason"])
    checked = initial_checklist._validate_result(result, inputs, reader, bindings=bindings, empty_reason=empty)
    return checked if checked is not None else result


def _evaluate(data, stage, root, checklist_path, result_path, checks):
    _require("draft" in data and (stage == "draft" or "final" in data), "STAGE_UNAVAILABLE")
    kind, inputs, reader, texts = _restore(data, root, checklist_path)
    output = None
    phase = stage
    try:
        if phase == "draft":
            prepared = _prepare_draft(kind, inputs, reader, data, texts)
            phase = "result"
            final = _resolve_draft(*prepared, data=data, texts=texts)
        else:
            final = _unpack(data["final"], texts)
        output = _validate(kind, inputs, reader, set(data["previousRead"]), final)
        observed = {**validation_outcome(None), **checks}
    except ValueError as exc:
        observed = validation_outcome(exc)
    validation = data["validation"]
    expected_phase = "result" if "result" in validation else "draft"
    expected = validation.get(expected_phase)
    _require(expected is not None and (not expected["passed"] or "responseSha256" in data),
             "OUTCOME_UNAVAILABLE")
    expected = {"stage": expected_phase, **expected}
    observed["stage"] = phase
    if expected["passed"] and "checks" in data:
        expected = {**expected, "checks": data["checks"]}
    matched = observed == expected
    if output is not None:
        observed["responseSha256"] = digest(output.model_dump(mode="json"))
        if observed["responseSha256"] != data.get("responseSha256"):
            observed["reasonCode"] = "RESULT_MISMATCH"
            matched = False
    if result_path is not None:
        _require(output is not None, "RESULT_UNAVAILABLE")
        if digest(json.loads(result_path.read_bytes())) != observed["responseSha256"]:
            observed["reasonCode"] = "RESULT_MISMATCH"
            matched = False
    return {"status": "PASS" if matched else "FAIL", "expected": expected, "observed": observed}


def replay(manifest: Path, out: Path, *, stage="result", document_root=None, checklist=None, result=None):
    """Read originals and capture only. Every replay receives its own private output."""
    source_dir = manifest.resolve().parent
    if stage not in {"result", "draft"} or (JOB_ID.fullmatch(source_dir.name)
                                            and out.resolve().is_relative_to(source_dir)):
        raise ValueError("새 재생 경로와 검증 단계를 확인하세요.")
    out.mkdir(parents=True, mode=0o700, exist_ok=False)
    summary = {"replayId": str(uuid4()), "stage": stage, "validatorVersion": code_version()}
    try:
        with _offline(), bind_trace(None), replay_checks() as checks:
            data = _read_capture(manifest)
            summary.update(analysisId=data["analysisId"], sourceRunId=data["runId"],
                           capturedVersion=data["validatorVersion"], type=data["request"]["type"])
            case = _evaluate(data, stage, document_root, checklist, result, checks)
    except Unavailable as exc:
        status = "FAIL" if exc.args[0] == "EXTERNAL_ACCESS_BLOCKED" else "UNVERIFIED"
        case = {"status": status, "reasonCode": exc.args[0]}
    except (NoticeInputError, ReviewInputError) as exc:
        case = {"status": "UNVERIFIED", "reasonCode": exc.code}
    except (OSError, TypeError, ValueError, KeyError, IndexError, AttributeError, RuntimeError, OverflowError):
        case = {"status": "UNVERIFIED", "reasonCode": "INPUT_UNAVAILABLE"}
    summary.update(case)
    write_json(out / "summary.json", summary)
    write_private(out / "cases.jsonl", json.dumps(summary, ensure_ascii=False) + "\n")
    reason = case.get("reasonCode") or case["observed"].get("reasonCode", "—")
    write_private(out / "report.md", f"# 로컬 검증 재생\n\n단계 {stage} · {case['status']} · {reason}\n"
                  "\n[검증 기록](summary.json) · [관측값](cases.jsonl)\n")
    return summary


def main():
    parser = argparse.ArgumentParser(description="비공개 검증 입력을 로컬에서만 재생합니다.", allow_abbrev=False)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--stage", choices=["draft", "result"], default="result")
    parser.add_argument("--document-root", type=Path, help="해시로 확인할 원본 저장소")
    parser.add_argument("--checklist", type=Path, help="저장된 이전 또는 검토 기준 체크리스트 JSON")
    parser.add_argument("--result", type=Path, help="별도로 대조할 공개 분석 결과 JSON")
    args = parser.parse_args()
    try:
        summary = replay(**vars(args))
    except (OSError, ValueError):
        parser.error("기존 경로에 덮어쓸 수 없습니다. 새 로컬 출력 폴더를 지정하세요.")
    print(summary["status"])
    return {"PASS": 0, "FAIL": 1, "UNVERIFIED": 2}[summary["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
