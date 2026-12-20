"""Validate structured checklist and notice evidence before saving an analysis result."""

import re
from collections.abc import Iterable

from .analysis import DocumentBlock, DocumentReader, Source
from .validation import NoticeCoverageError, ValidationIssue
from .citations import contains_quote
from .contracts import ChecklistItem, NoticeEvidence, SubmissionUnit


REVISION_CATEGORIES = frozenset({"DOCUMENT", "REQUIREMENT", "ELIGIBILITY", "DEADLINE", "RESUBMISSION", "GENERAL"})
REVISION_KINDS = frozenset({"ADDED", "UPDATED", "REMOVED"})
SUBMISSION_UNIT_CODES = frozenset({"PRICE_BID", "JOINT_AGREEMENT", "PROPOSAL"})
MAX_TITLE_UTF16_UNITS = 500
# Java String.strip uses Character.isWhitespace. Python additionally strips
# U+0085 and the non-breaking spaces U+00A0, U+2007 and U+202F.
_JAVA_WHITESPACE = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2008\u2009\u200a\u2028\u2029\u205f\u3000"
)

EvidenceText = dict[tuple[str, str | None, str], str]
VERSION_PATTERN = re.compile(r"(?<![A-Za-z])([A-Za-z]{2,})\)?[ \t]*(\d+\.\d+(?:\.\d+)*)")


def conflicting_version(expected: str, cited: str) -> bool:
    """Compare a single explicit version on both sides. Leave absent or mixed labels to the model."""
    left = set(VERSION_PATTERN.findall(expected.casefold()))
    right = set(VERSION_PATTERN.findall(cited.casefold()))
    if len(left) != 1 or len(right) != 1:
        return False
    name, version = next(iter(left))
    other_name, other_version = next(iter(right))
    return name == other_name and version != other_version


def validate_checklist_structure(
    items: list[ChecklistItem],
    units: list[SubmissionUnit],
    *,
    previous_item_ids: set[str] | None = None,
    current_version_id: str | None = None,
) -> None:
    if [item.position for item in items] != list(range(1, len(items) + 1)):
        raise ValueError("체크리스트 position은 1부터 차례대로 지정해야 합니다.")

    linked_ids = [item.previousItemId for item in items if item.previousItemId is not None]
    if not set(linked_ids).issubset(previous_item_ids or set()) or len(linked_ids) != len(set(linked_ids)):
        raise ValidationIssue("DUPLICATE_DISPOSITION", "이전 체크리스트 항목은 확인된 ID에 한 번만 연결할 수 있습니다.")

    if any(not item.title.strip() for item in items) or any(not unit.label.strip() for unit in units):
        raise ValueError("제출 요건과 제출 단위의 이름을 비워 둘 수 없습니다.")
    # Spring measures the stripped title with Java String.length().
    if any(len(item.title.strip(_JAVA_WHITESPACE).encode("utf-16-le")) // 2 > MAX_TITLE_UTF16_UNITS for item in items):
        raise NoticeCoverageError(f"체크리스트 항목 제목은 UTF-16 기준 {MAX_TITLE_UTF16_UNITS}자 이내로 작성해 주세요.")
    if any(not name.strip() for item in items for name in item.requiredDocuments):
        raise ValueError("필요한 서류를 기록할 때는 서류 이름을 지정해야 합니다.")

    if any(item.dueAt is not None and item.dueAt.utcoffset() is None for item in items):
        raise ValueError("제출 기한에는 시간대가 필요합니다.")
    if any(not item.evidence for item in items) or any(not unit.evidence for unit in units):
        raise ValidationIssue("EMPTY_EVIDENCE", "각 요건과 제출 단위에 공고 원문 근거가 필요합니다.")
    for item in items:
        expected = f"{item.title} {item.criteria or ''}"
        current = [ref.excerpt for ref in item.evidence if ref.noticeVersionId == current_version_id]
        # Historical versions must not hide a conflict with a single explicit current version.
        if conflicting_version(expected, "\n".join(ref.excerpt for ref in item.evidence)) or (
            0 < len(current) < len(item.evidence) and conflicting_version(expected, "\n".join(current))
        ):
            raise NoticeCoverageError(f"체크리스트 {item.position}번의 규격 버전이 공고 근거와 다릅니다.")

    unit_codes = [unit.unitCode for unit in units]
    if not set(unit_codes).issubset(SUBMISSION_UNIT_CODES) or len(unit_codes) != len(set(unit_codes)):
        raise ValueError("제출 단위 코드는 등록된 값으로 중복 없이 지정해야 합니다.")


def read_notice_evidence(
    reader: DocumentReader, versions: dict[Source, str], attachments: dict[str, str | None]
) -> EvidenceText:
    return {
        (versions[source], attachments[document_id], locator): original
        for (source, document_id, locator), original in reader.read_text.items()
    }


def read_notice_details(
    reader: DocumentReader, versions: dict[Source, str], attachments: dict[str, str | None],
) -> dict[tuple[str, str | None, str], DocumentBlock]:
    return {
        (versions[source], attachments[document_id], locator): block
        for (source, document_id, locator), block in reader.read_details.items()
    }


def citation_key(ref: NoticeEvidence) -> tuple[str, str | None, str]:
    return ref.noticeVersionId, ref.attachmentId, ref.location


def validate_notice_evidence(
    references: Iterable[NoticeEvidence], excerpts: EvidenceText,
    details: dict[tuple[str, str | None, str], DocumentBlock] | None = None,
) -> None:
    for ref in references:
        key = citation_key(ref)
        original = excerpts.get(key)
        if not contains_quote(original, ref.excerpt, details.get(key) if details else None):
            raise ValidationIssue("QUOTE_MISMATCH", "분석 결과에 실제 읽은 공고 원문과 일치하지 않는 근거가 있습니다.")


_NUMBER = re.compile(r"\d+(?:[.,:．，：]\d+)*")


def _numbers(texts: Iterable[str | None]) -> set[str]:
    return {number for text in texts if text for number in _NUMBER.findall(text)}


def require_intact_evidence(
    groups: Iterable[ChecklistItem | SubmissionUnit],
    details: dict[tuple[str, str | None, str], DocumentBlock],
) -> None:
    """A partial file can still contain intact paragraphs. Only inspect cited spans."""
    for group in groups:
        damaged, intact = [], []
        for ref in group.evidence:
            block = details.get(citation_key(ref))
            target = damaged if block is not None and block.has_inline_gap else intact
            target.append(ref.excerpt)
        if not damaged:
            continue
        # An unrelated intact heading cannot substantiate a quantity or version
        # copied exclusively from a broken span. Time bindings are checked separately.
        claims = [group.applicability]
        if isinstance(group, ChecklistItem):
            claims.extend([group.title, group.criteria, group.submissionMethod, *group.requiredDocuments])
        else:
            claims.append(group.label)
        if not intact or (_numbers(claims) & _numbers(damaged)) - _numbers(intact):
            raise ValidationIssue("INLINE_GAP", "판독이 끊긴 부분 이외에 온전한 공고 근거가 필요합니다.",
                                  position=getattr(group, "position", None))


def intact_excerpts(
    excerpts: EvidenceText, details: dict[tuple[str, str | None, str], DocumentBlock]
) -> EvidenceText:
    return {key: text for key, text in excerpts.items() if not details[key].has_inline_gap}
