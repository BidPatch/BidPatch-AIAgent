"""Validate structured checklist and notice evidence before saving an analysis result."""

import re
from collections.abc import Iterable

from .analysis import DocumentReader, Source
from .citations import contains_quote
from .contracts import ChecklistItem, NoticeEvidence, SubmissionUnit


REVISION_CATEGORIES = frozenset({"DOCUMENT", "REQUIREMENT", "ELIGIBILITY", "DEADLINE", "RESUBMISSION", "GENERAL"})
REVISION_KINDS = frozenset({"ADDED", "UPDATED", "REMOVED"})
SUBMISSION_UNIT_CODES = frozenset({"PRICE_BID", "JOINT_AGREEMENT", "PROPOSAL"})

EvidenceText = dict[tuple[str, str | None, str], str]
_VERSION = re.compile(r"(?<![A-Za-z])([A-Za-z]{2,})\)?[ \t]*(\d+\.\d+(?:\.\d+)*)")


class NoticeCoverageError(ValueError):
    """A link, explicit version or deadline conflicts with the supplied evidence."""


def conflicting_version(expected: str, cited: str) -> bool:
    """Compare a single explicit version on both sides. Leave absent or mixed labels to the model."""
    left = set(_VERSION.findall(expected.casefold()))
    right = set(_VERSION.findall(cited.casefold()))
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
) -> None:
    if [item.position for item in items] != list(range(1, len(items) + 1)):
        raise ValueError("체크리스트 position은 1부터 차례대로 지정해야 합니다.")

    linked_ids = [item.previousItemId for item in items if item.previousItemId is not None]
    if not set(linked_ids).issubset(previous_item_ids or set()) or len(linked_ids) != len(set(linked_ids)):
        raise ValueError("이전 체크리스트 항목은 확인된 ID에 한 번만 연결할 수 있습니다.")

    if any(not item.title.strip() for item in items) or any(not unit.label.strip() for unit in units):
        raise ValueError("제출 요건과 제출 단위의 이름을 비워 둘 수 없습니다.")
    if any(not name.strip() for item in items for name in item.requiredDocuments):
        raise ValueError("필요한 서류를 기록할 때는 서류 이름을 지정해야 합니다.")

    if any(item.dueAt is not None and item.dueAt.utcoffset() is None for item in items):
        raise ValueError("제출 기한에는 시간대가 필요합니다.")
    if any(not item.evidence for item in items) or any(not unit.evidence for unit in units):
        raise ValueError("각 요건과 제출 단위에 공고 원문 근거가 필요합니다.")
    for item in items:
        if conflicting_version(f"{item.title} {item.criteria or ''}", "\n".join(ref.excerpt for ref in item.evidence)):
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


def validate_notice_evidence(references: Iterable[NoticeEvidence], excerpts: EvidenceText) -> None:
    for ref in references:
        original = excerpts.get((ref.noticeVersionId, ref.attachmentId, ref.location))
        if not contains_quote(original, ref.excerpt):
            raise ValueError("분석 결과에 실제 읽은 공고 원문과 일치하지 않는 근거가 있습니다.")
