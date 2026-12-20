"""Load the checklist and uploaded documents fixed for a document review."""

from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from .analysis import Document, prepare_document_for_reading
from .citations import contains_quote
from .contracts import (
    DocumentReviewRequest,
    Identifier,
    StoredChecklist as ReviewChecklist,
    StoredChecklistItem as ReviewChecklistItem,
    WireModel,
)
from .document_parser import DocumentParseError, parse_document
from .notice_loader import (
    NoticeFile, NoticeInputError, NoticeManifest, NoticeVersion, OriginalFiles,
    inferred_file_name, load_initial_version,
)


class ReviewInputError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ReviewSource(WireModel):
    id: Identifier
    checklist: ReviewChecklist
    documents: list[NoticeFile]
    history: NoticeManifest | None = None


class ReviewManifest(WireModel):
    reviews: list[ReviewSource]


@dataclass(frozen=True)
class ReviewInput:
    review_id: str
    checklist: ReviewChecklist
    documents: list[Document]


def load_review_input(
    request: DocumentReviewRequest,
    *,
    manifest_path: str | Path,
    document_root: str | Path | None = None,
) -> ReviewInput:
    """Resolve a review ID in the local manifest and parse only its pinned files."""
    manifest_file = Path(manifest_path)
    try:
        manifest = ReviewManifest.model_validate_json(manifest_file.read_bytes())
    except FileNotFoundError as exc:
        raise ReviewInputError("REVIEW_MANIFEST_NOT_FOUND", "로컬 검토 목록을 찾을 수 없습니다.") from exc
    except OSError as exc:
        raise ReviewInputError("REVIEW_MANIFEST_READ_FAILED", "로컬 검토 목록을 읽을 수 없습니다.") from exc
    except ValidationError as exc:
        raise ReviewInputError("INVALID_REVIEW_MANIFEST", "로컬 검토 목록의 형식이 올바르지 않습니다.") from exc

    reviews_by_id = {review.id: review for review in manifest.reviews}
    if len(reviews_by_id) != len(manifest.reviews):
        raise ReviewInputError("INVALID_REVIEW_MANIFEST", "검토 ID가 중복되어 있습니다.")
    review = reviews_by_id.get(request.reviewId)
    if review is None:
        raise ReviewInputError("REVIEW_NOT_FOUND", "요청한 검토를 찾을 수 없습니다.")

    root = Path(document_root) if document_root is not None else manifest_file.parent
    return load_pinned_review(review, root)


def _manifest_previous(review: ReviewSource) -> NoticeVersion | None:
    if not review.history:
        return None
    versions = review.history.versions
    pinned = next((v for v in versions if v.id == review.checklist.noticeVersionId), None)
    if not pinned:
        return None
    return next((v for v in versions if v.notice_number == pinned.notice_number
                 and v.version_number + 1 == pinned.version_number), None)


def _verify_history(review: ReviewSource, root: Path, previous: NoticeVersion | None) -> None:
    """A previous ID identifies one stored owner. It never authorizes a whole version."""
    checklist = review.checklist
    historical = [(item, ref) for item in checklist.items for ref in item.evidence
                  if ref.noticeVersionId != checklist.noticeVersionId]
    if not historical:
        return
    linked = [item.previousItemId for item in checklist.items if item.previousItemId is not None]
    if len(linked) != len(set(linked)):
        raise ReviewInputError("INVALID_REVIEW_INPUT", "같은 이전 항목에 여러 요건이 연결되어 있습니다.")
    previous = previous or _manifest_previous(review)
    if previous is None or previous.id == checklist.noticeVersionId:
        raise ReviewInputError("INVALID_REVIEW_INPUT", "직전 공고와 기준 항목의 이전 근거를 확인해 주세요.")
    owners = {}
    prior = previous.checklist
    if prior is not None and prior.status == "READY":
        owners = {item.id: item.evidence for item in prior.items}
        if prior.noticeVersionId != previous.id or len(owners) != len(prior.items):
            raise ReviewInputError("INVALID_REVIEW_INPUT", "직전 체크리스트의 버전 또는 항목 ID가 올바르지 않습니다.")
    direct = []
    for item, ref in historical:
        if item.previousItemId is not None:
            if item.previousItemId not in owners:
                raise ReviewInputError("INVALID_REVIEW_INPUT", "연결된 이전 항목을 확인할 수 없습니다.")
            if ref in owners[item.previousItemId]:
                continue
            if any(ref in evidence for evidence in owners.values()):
                raise ReviewInputError("INVALID_REVIEW_INPUT", "다른 이전 항목의 저장 근거를 재사용할 수 없습니다.")
        if ref.noticeVersionId != previous.id:
            raise ReviewInputError("INVALID_REVIEW_INPUT", "연결된 이전 항목의 저장 근거와 일치하지 않습니다.")
        direct.append(ref)

    # Partial amendments may cite an unchanged passage of the immediate
    # predecessor directly, even if there was no READY checklist for it.
    if direct:
        try:
            source = load_initial_version(previous, root, infer_body_format=True)
        except NoticeInputError as exc:
            raise ReviewInputError(exc.code, "직전 공고 원문을 검증할 수 없습니다.") from exc
        blocks = {(source.attachments[doc.document_id], block.locator): block
                  for doc in source.current.documents for block in prepare_document_for_reading(doc).blocks}
        for ref in direct:
            block = blocks.get((ref.attachmentId, ref.location))
            if not block or block.has_inline_gap or not contains_quote(block.text, ref.excerpt, block):
                raise ReviewInputError("INVALID_REVIEW_INPUT", "직전 공고 원문의 위치 또는 인용문이 일치하지 않습니다.")


def load_pinned_review(
    review: ReviewSource,
    document_root: Path,
    *,
    previous: NoticeVersion | None = None,
) -> ReviewInput:
    checklist = review.checklist
    if checklist.status != "READY":
        raise ReviewInputError("REVIEW_CHECKLIST_NOT_READY", "기준 체크리스트가 아직 준비되지 않았습니다.")
    if not checklist.items:
        raise ReviewInputError("REVIEW_CHECKLIST_EMPTY", "검토할 체크리스트 항목이 없습니다.")
    for item in checklist.items:
        if not item.title.strip() or not item.evidence or any(
            not ref.location.strip() or not ref.excerpt.strip()
            for ref in item.evidence
        ):
            raise ReviewInputError("INVALID_REVIEW_INPUT", "기준 항목의 제목과 공고 원문 근거를 확인해 주세요.")
        if item.dueAt is not None and item.dueAt.utcoffset() is None:
            raise ReviewInputError("INVALID_REVIEW_INPUT", "제출 기한에 시간대가 필요합니다.")
    if not review.documents:
        raise ReviewInputError("REVIEW_DOCUMENTS_MISSING", "이 검토에 지정된 서류가 없습니다.")
    if len({item.id for item in checklist.items}) != len(checklist.items):
        raise ReviewInputError("INVALID_REVIEW_INPUT", "기준 체크리스트의 항목 ID가 중복되어 있습니다.")
    if len({file.id for file in review.documents}) != len(review.documents):
        raise ReviewInputError("INVALID_REVIEW_INPUT", "이 검토에 같은 문서 ID가 중복되어 있습니다.")
    _verify_history(review, document_root, previous)
    documents: list[Document] = []
    originals = OriginalFiles(document_root)
    digests: set[str] = set()
    for file in review.documents:
        try:
            _, data = originals.read(file, file.id)
            if data is None or originals.digest(file) in digests:
                continue
            name = file.file_name if Path(file.file_name).suffix else inferred_file_name(file.file_name, data)
            blocks = parse_document(data, name, require_pdf_text_on_content_pages=True)
        except NoticeInputError as exc:
            raise ReviewInputError(exc.code, f"{exc} 검토할 파일을 다시 업로드해 주세요.") from exc
        except DocumentParseError as exc:
            if exc.code == "DOCUMENT_PARSER_UNAVAILABLE":
                raise ReviewInputError(exc.code, f"{file.file_name}을 읽는 도구가 준비되지 않았습니다. {exc}") from exc
            raise ReviewInputError(
                exc.code,
                f"{file.file_name} 원문을 분석할 수 없습니다. {exc} 검토할 파일을 다시 업로드해 주세요.",
            ) from exc
        # Re-uploading the exact same proof under another key must not increase its quantity.
        digest = originals.digest(file)
        digests.add(digest)
        documents.append(Document(document_id=file.id, name=file.file_name, blocks=blocks).pin_source(
            file.storage_key, digest,
        ))

    return ReviewInput(review_id=review.id, checklist=checklist, documents=documents)
