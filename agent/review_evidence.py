"""Compare explicit versions and deadlines in cited document text."""

from __future__ import annotations

from datetime import datetime

from .citations import quotes_overlap
from .contracts import DocumentEvidence, StoredChecklistItem
from .deadline_text import filing_dates, filing_subjects
from .notice_loader import SEOUL_TIME
from .notice_result_validation import conflicting_version


def evidence_conflict(
    item: StoredChecklistItem, evidence: list[DocumentEvidence], originals: dict[tuple[str, str], str]
) -> str | None:
    if item.dueAt is not None:
        due = item.dueAt.astimezone(SEOUL_TIME)
        subjects = filing_subjects(item.title, item.requiredDocuments)
        # Resolve a shortened quote against its own source, so quoting just
        # the start of an interval cannot turn it into the deadline.
        for ref in evidence:
            source = originals[ref.documentId, ref.location]
            fields = [
                field for field in filing_dates([(ref.location, source)])
                if quotes_overlap(source, ref.excerpt, field.field_text)
            ]
            for field in fields or filing_dates([(ref.location, ref.excerpt)]):
                if field.subject and subjects and field.subject not in subjects:
                    continue
                if field.value is None:
                    return "인용한 서류의 마감일시를 정확히 판독할 수 없습니다."
                expected = due if isinstance(field.value, datetime) else due.date()
                if field.value != expected:
                    return "인용한 서류의 마감과 체크리스트에 기록된 마감이 다릅니다."
    quote = "\n".join(ref.excerpt for ref in evidence)
    if conflicting_version(f"{item.title} {item.criteria or ''}", quote):
        return "인용한 서류의 규격 버전과 체크리스트에 기록된 버전이 다릅니다."
    return None
