"""Compare explicit, applicable facts across the documents read for one review."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime

from .citations import quotes_overlap
from .contracts import DocumentEvidence, StoredChecklistItem
from .deadline_text import filing_channel, filing_dates, filing_subjects
from .notice_loader import SEOUL_TIME
from .notice_result_validation import VERSION_PATTERN

Location = tuple[str, str]
# Only compare direct statements about this contract. In particular a dated
# example in a sample form is not evidence of a different submission window.
_OTHER_CONTEXT = re.compile(
    r"예시|예제|예를\s*들어|예\s*[):：]|참고용|적용\s*제외|"
    r"(?:과거|전년도|다른|별도|기존|이전|종전|타)\s*(?:사업|계약|프로젝트|입찰|공고)|"
    r"(?:계약|사업)\s*기간|변경\s*전"
)
_SCOPE_PAIRS = (
    (r"웹|홈페이지", r"모바일\s*앱|애플리케이션|어플리케이션"),
    (r"내부|인트라넷", r"외부|대외"),
    (r"관리자", r"일반\s*사용자|대국민"),
)


@dataclass(frozen=True)
class EvidenceConflict:
    reason: str
    locations: tuple[Location, ...]


@dataclass(frozen=True)
class _Fact:
    location: Location
    value: str | date
    cited: bool


def _same(left: str | date, right: str | date) -> bool:
    if type(left) is date and isinstance(right, datetime):
        return left == right.date()
    if type(right) is date and isinstance(left, datetime):
        return left.date() == right
    return left == right


def _different_scope(expected: str, candidate: str) -> bool:
    if _OTHER_CONTEXT.search(candidate):
        return True
    for left, right in _SCOPE_PAIRS:
        a = (bool(re.search(left, expected)), bool(re.search(right, expected)))
        b = (bool(re.search(left, candidate)), bool(re.search(right, candidate)))
        if sum(a) == sum(b) == 1 and a != b:
            return True
    return False


def _conflict(rows: list[_Fact], expected: str | datetime, satisfied: bool, reason: str) -> EvidenceConflict | None:
    """A single mismatch may justify an update. Opposing proofs need a human."""
    # Prefer a precise clock to a bare date when both were read.
    first = next((row for row in rows if isinstance(row.value, datetime)), None)
    if first is None and rows:
        first = rows[0]
    if first:
        for row in rows:
            if not _same(first.value, row.value):
                return EvidenceConflict(reason, tuple(dict.fromkeys((first.location, row.location))))
    if satisfied:
        for row in rows:
            if row.cited and not _same(row.value, expected):
                return EvidenceConflict(reason, (row.location,))
    return None


def evidence_conflict(
    item: StoredChecklistItem, evidence: list[DocumentEvidence], originals: dict[Location, str],
    *, satisfied: bool = True,
) -> EvidenceConflict | None:
    criterion = f"{item.title} {item.criteria or ''} {item.applicability or ''}"
    cited = defaultdict(list)
    for ref in evidence:
        cited[ref.documentId, ref.location].append(ref.excerpt)

    labels = set(VERSION_PATTERN.findall(criterion.casefold()))
    if len(labels) == 1:
        name, expected = labels.pop()
        facts = []
        selected = " ".join(ref.excerpt for ref in evidence)
        for location, source in originals.items():
            for clause in re.split(r"[\n;。]|(?<=\.)\s+", source):
                for other, version in VERSION_PATTERN.findall(clause.casefold()):
                    if other != name or _different_scope(criterion, clause) or _different_scope(selected, clause):
                        continue
                    facts.append(_Fact(location, version, location in cited))
        conflict = _conflict(facts, expected, satisfied, "제출 서류와 검토 기준에서 같은 규격의 버전이 서로 다릅니다.")
        if conflict:
            return conflict

    if item.dueAt is None:
        return None
    due = item.dueAt.astimezone(SEOUL_TIME)
    subjects = filing_subjects(item.title, item.requiredDocuments) or filing_subjects(criterion, [])
    method = filing_channel(f"{item.title} {item.submissionMethod or ''}")
    documents = defaultdict(list)
    for (doc, loc), text in originals.items():
        documents[doc].append((loc, text))
    schedules = defaultdict(list)
    for doc, blocks in documents.items():
        for field in filing_dates(blocks):
            key = (doc, field.location)
            source = originals[key]
            direct = any(quotes_overlap(source, quote, field.field_text) for quote in cited.get(key, ()))
            if field.subject and subjects and field.subject not in subjects:
                continue
            if not direct and (len(subjects) != 1 or field.subject not in subjects):
                continue
            if _different_scope(criterion, field.heading):
                continue
            channel = "visit" if field.channel == "manual" else field.channel
            expected_channel = "visit" if method == "manual" else method
            if "unspecified" not in {channel, expected_channel} and channel != expected_channel:
                continue
            if field.value is None:
                if satisfied and direct:
                    return EvidenceConflict("인용한 서류의 마감일시를 정확히 판독할 수 없습니다.", (key,))
                continue
            if channel == "unspecified":
                channel = expected_channel
            schedules[field.subject, channel].append(_Fact(key, field.value, direct))
    for rows in schedules.values():
        problem = _conflict(rows, due, satisfied, "제출 서류와 검토 기준에서 같은 업무의 마감일시가 서로 다릅니다.")
        if problem:
            return problem
    return None
