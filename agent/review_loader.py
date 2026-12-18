"""Load the checklist and uploaded documents fixed for a document review."""

from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from .analysis import Document
from .contracts import (
    DocumentReviewRequest,
    Identifier,
    StoredChecklist as ReviewChecklist,
    StoredChecklistItem as ReviewChecklistItem,
    WireModel,
)
from .document_parser import DocumentParseError, parse_document
from .notice_loader import NoticeFile, NoticeInputError, OriginalFiles, inferred_file_name


class ReviewInputError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ReviewSource(WireModel):
    id: Identifier
    checklist: ReviewChecklist
    documents: list[NoticeFile]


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


def load_pinned_review(
    review: ReviewSource,
    document_root: Path,
    *,
    verified_previous_sources: frozenset[tuple[str, str | None]] = frozenset(),
) -> ReviewInput:
    checklist = review.checklist
    if checklist.status != "READY":
        raise ReviewInputError("REVIEW_CHECKLIST_NOT_READY", "기준 체크리스트가 아직 준비되지 않았습니다.")
    if not checklist.items:
        raise ReviewInputError("REVIEW_CHECKLIST_EMPTY", "검토할 체크리스트 항목이 없습니다.")
    for item in checklist.items:
        if not item.title.strip() or not item.evidence or any(
            not ref.location.strip() or not ref.excerpt.strip()
            or (
                item.previousItemId is None and ref.noticeVersionId != checklist.noticeVersionId
                and (ref.noticeVersionId, ref.attachmentId) not in verified_previous_sources
            )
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
    documents: list[Document] = []
    originals = OriginalFiles(document_root)
    digests: set[str] = set()
    for file in review.documents:
        try:
            _, data = originals.read(file, file.id)
            if data is None:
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
        if digest not in digests:
            digests.add(digest)
            documents.append(Document(document_id=file.id, name=file.file_name, blocks=blocks))

    return ReviewInput(review_id=review.id, checklist=checklist, documents=documents)
