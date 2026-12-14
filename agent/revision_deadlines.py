"""Check deadline changes that can be established from explicit notice-body schedules."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .contracts import ChecklistItem, NoticeEvidence, RevisionResult
from .notice_loader import RevisionDocuments
from .notice_result_validation import EvidenceText


SEOUL_TIME = timezone(timedelta(hours=9))
SUBMISSION_SUBJECTS = {
    "proposal": r"(?:기술\s*)?제안서",
    "price": r"가격\s*(?:입찰(?:서)?|투찰)",
    "joint": r"공동\s*수급(?:\s*표준)?\s*협정서",
    "documents": r"(?:입찰|제출)\s*서류",
}
SUBJECT = "|".join(f"(?P<{kind}>{pattern})" for kind, pattern in SUBMISSION_SUBJECTS.items())
SUBJECT_PATTERN = re.compile(SUBJECT)
LIST_PREFIX = re.compile(r"^\s*(?:(?:\d+(?:[-.]\d+)*[.)]?|[○●□■·-])\s+)?")
SECTION = re.compile(rf"(?:{SUBJECT})\s*제출\s*[:：]?")
SCHEDULE = re.compile(
    rf"(?:(?:{SUBJECT})\s*)?제출\s*(?:마감\s*(?:일시|일|기한)?|기한|기간)"
    r"\s*(?:은|는|[:：|])?\s*(?P<schedule>\d.*)"
)
DATE_TIME = re.compile(
    r"(?:(?P<year>\d{4})\s*(?:[./-]|년)\s*)?"
    r"(?P<month>\d{1,2})\s*(?:[./-]|월)\s*(?P<day>\d{1,2})\s*(?:일|\.)?"
    r"(?:\s*\([월화수목금토일](?:요일)?\))?(?:\s*(?P<hour>\d{1,2}):(?P<minute>\d{2}))?"
)
RANGE_SEPARATOR = re.compile(r"\s*(?:[~∼～]|부터)\s*")
SCHEDULE_SUFFIX = re.compile(r"\s*(?:까지(?:입니다)?|입니다|임)?\.?$")


@dataclass(frozen=True)
class Deadline:
    time: datetime
    location: str
    date_text: str


def _schedule_end(schedule: str) -> tuple[datetime, str] | None:
    dates = RANGE_SEPARATOR.split(SCHEDULE_SUFFIX.sub("", schedule.strip()))
    if len(dates) > 2:
        return None
    end = DATE_TIME.fullmatch(dates[-1])
    if end is None or end["hour"] is None:
        return None
    start = DATE_TIME.fullmatch(dates[0]) if len(dates) == 2 else None
    if len(dates) == 2 and start is None:
        return None
    year = end["year"] or (start["year"] if start else None)
    if year is None:
        return None
    try:
        due = datetime(int(year), int(end["month"]), int(end["day"]),
                       int(end["hour"]), int(end["minute"]), tzinfo=SEOUL_TIME)
        if start is not None:
            beginning = datetime(int(start["year"] or year), int(start["month"]), int(start["day"]),
                                 int(start["hour"] or 0), int(start["minute"] or 0), tzinfo=SEOUL_TIME)
            if beginning > due:
                return None
    except ValueError:
        return None
    return due, end[0]


def _body_deadlines(version_id: str, excerpts: EvidenceText) -> dict[str, list[Deadline]]:
    deadlines: dict[str, list[Deadline]] = defaultdict(list)
    for (version, attachment, location), text in excerpts.items():
        if version != version_id or attachment is not None:
            continue
        section = None
        for line in text.splitlines():
            line = LIST_PREFIX.sub("", line).strip()
            if not line:
                continue
            row = SCHEDULE.fullmatch(line)
            if row:
                kind = next((subject for subject in SUBMISSION_SUBJECTS if row[subject]), section)
                due = _schedule_end(row["schedule"])
                if kind and due:
                    deadlines[kind].append(Deadline(due[0], location, due[1]))
            header = SECTION.fullmatch(line)
            section = header.lastgroup if header else None

    # A body can quote several revisions or several lots. Compare only dates with one value per kind.
    return {kind: rows for kind, rows in deadlines.items() if len({row.time for row in rows}) == 1}


def _cites_date(refs: list[NoticeEvidence], rows: list[Deadline], version_id: str) -> bool:
    for ref in refs:
        if ref.noticeVersionId != version_id or ref.attachmentId is not None:
            continue
        quote = " ".join(ref.excerpt.split())
        for row in rows:
            if ref.location != row.location:
                continue
            date_text = " ".join(row.date_text.split())
            if date_text in quote:
                return True
            # A citation can omit the year when it appeared at the start of a range or full date.
            if quote in date_text and (match := DATE_TIME.fullmatch(quote)) and match["hour"] is not None:
                return True
    return False


def _matches_kind(item: ChecklistItem, kind: str, current: dict[str, list[Deadline]]) -> bool:
    subjects = {match.lastgroup for match in SUBJECT_PATTERN.finditer(item.title)}
    if not subjects:
        subjects = {match.lastgroup for name in item.requiredDocuments for match in SUBJECT_PATTERN.finditer(name)}
    if not subjects or kind in subjects:
        return True
    if kind != "documents":
        return False
    # A separately stated deadline can differ from the overall submission deadline.
    return any(subject not in current or current[subject][0].time == current[kind][0].time
               for subject in subjects & {"proposal", "price"})


def validate_notice_deadline_changes(result: RevisionResult, documents: RevisionDocuments, excerpts: EvidenceText) -> None:
    previous = _body_deadlines(documents.fromVersionId, excerpts)
    current = _body_deadlines(documents.toVersionId, excerpts)
    checklist = documents.previousChecklist
    previous_items = checklist.items if checklist is not None and checklist.status == "READY" else []
    for kind, before in previous.items():
        after = current.get(kind)
        if not after or before[0].time == after[0].time:
            continue
        updated_positions = {
            item.position for item in result.checklistItems
            if item.dueAt == after[0].time and _matches_kind(item, kind, current)
            and _cites_date(item.evidence, after, documents.toVersionId)
        }
        matched_changes = [
            change for change in result.changes
            if change.category == "DEADLINE" and change.kind == "UPDATED"
            and updated_positions.intersection(change.newItemPositions)
            and _cites_date(change.beforeEvidence, before, documents.fromVersionId)
            and _cites_date(change.afterEvidence, after, documents.toVersionId)
        ]
        expected = after[0].time.strftime("%Y-%m-%d %H:%M %z")
        if not matched_changes:
            raise ValueError(f"공고 원문에서 확인한 제출 마감 변경({expected})이 변경 내역 또는 최신 체크리스트에 빠졌습니다.")

        affected_ids = {
            item.id for item in previous_items
            if item.dueAt == before[0].time and _matches_kind(item, kind, current)
            and _cites_date(item.evidence, before, documents.fromVersionId)
        }
        covered_links = {
            (item_id, position) for change in matched_changes for item_id in change.previousItemIds
            for position in updated_positions.intersection(change.newItemPositions)
        }
        for item in result.checklistItems:
            if item.previousItemId in affected_ids and (item.previousItemId, item.position) not in covered_links:
                raise ValueError(f"이전 요건 '{item.previousItemId}'을 이어받은 항목에 새 제출 마감({expected})이 연결되지 않았습니다.")
