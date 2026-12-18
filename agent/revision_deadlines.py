"""Check deadline changes that can be established from notice documents and official metadata."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from .analysis import Snapshot, prepare_document_for_reading
from .contracts import ChecklistItem, NoticeEvidence, RevisionResult
from .deadline_text import cites_time, filing_dates, filing_subjects
from .notice_loader import BID_DEADLINE_LOCATION, SEOUL_TIME, InitialChecklistDocuments, RevisionDocuments
from .notice_result_validation import EvidenceText


@dataclass(frozen=True)
class Deadline:
    time: datetime
    location: str
    date_text: str
    attachment_id: str | None


def _deadlines(
    version_id: str, snapshot: Snapshot, attachments: dict[str, str | None], excerpts: EvidenceText
) -> dict[str, list[Deadline]]:
    deadlines: dict[str, list[Deadline]] = defaultdict(list)
    # The order in which the agent called its tools need not be the document order.
    for document in snapshot.documents:
        attachment = attachments[document.document_id]
        blocks = []
        for block in prepare_document_for_reading(document).blocks:
            location = block.locator
            text = excerpts.get((version_id, attachment, location), "")
            if attachment is None and location == BID_DEADLINE_LOCATION:
                date_text = text.removeprefix("입찰 마감일시 ").removesuffix(" (한국시간)")
                time = datetime.fromisoformat(date_text)
                time = time.astimezone(SEOUL_TIME) if time.tzinfo else time.replace(tzinfo=SEOUL_TIME)
                deadlines["official"].append(Deadline(time, location, date_text, None))
                continue
            blocks.append((location, text))
        for field in filing_dates(blocks):
            if not field.subject:
                continue
            if field.value is None:
                raise ValueError(f"{document.name} {field.location}의 제출 마감일시를 확인해 주세요.")
            if isinstance(field.value, datetime):
                deadlines[field.subject].append(Deadline(field.value, field.location, field.literal, attachment))

    # Multiple lots or a quotation of an old date in one source are ambiguous.
    # Disagreeing explicit deadlines across sources require reconciliation.
    unique = {}
    for kind, rows in deadlines.items():
        if len({row.time for row in rows}) == 1:
            unique[kind] = rows
        elif len({row.attachment_id for row in rows}) > 1:
            raise ValueError("같은 서류의 제출 마감일이 공고 자료마다 다릅니다. 적용 기한을 확인해 주세요.")
    return unique


def _cites_date(refs: list[NoticeEvidence], rows: list[Deadline], version_id: str) -> bool:
    for ref in refs:
        if ref.noticeVersionId != version_id:
            continue
        quote = " ".join(ref.excerpt.split())
        for row in rows:
            if ref.attachmentId != row.attachment_id or ref.location != row.location:
                continue
            date_text = " ".join(row.date_text.split())
            if cites_time(quote, date_text):
                return True
    return False


def _matches_kind(item: ChecklistItem, kind: str, current: dict[str, list[Deadline]]) -> bool:
    subjects = filing_subjects(item.title, item.requiredDocuments)
    if not subjects or kind in subjects:
        return True
    if kind != "documents":
        return False
    # A separately stated deadline can differ from the overall submission deadline.
    return any(subject not in current or current[subject][0].time == current[kind][0].time
               for subject in subjects & {"proposal", "price"})


def _is_official_deadline(ref: NoticeEvidence) -> bool:
    return ref.attachmentId is None and ref.location == BID_DEADLINE_LOCATION


def _validate_item_deadlines(items: list[ChecklistItem], current: dict[str, list[Deadline]]) -> None:
    """Check even an unchanged subject's deadline when other dates move."""
    for item in items:
        if item.dueAt is None or not item.evidence:
            continue
        subjects = filing_subjects(item.title, item.requiredDocuments)
        if not subjects:
            continue
        if all(map(_is_official_deadline, item.evidence)):
            raise ValueError("공식 입찰 마감 정보만으로 개별 서류의 제출 기한을 지정할 수 없습니다.")
        # A mixed citation cannot supersede a separately stated deadline. Do not
        # assign official or other subjects' times to unresolved or relative dates.
        for subject in subjects:
            rows = current.get(subject)
            if rows and item.dueAt != rows[0].time:
                raise ValueError(
                    f"체크리스트 {item.position}번 제출 기한이 {rows[0].location}에 명시된 해당 서류의 "
                    f"마감({rows[0].time.isoformat()})과 다릅니다."
                )


def validate_initial_deadlines(
    items: list[ChecklistItem], documents: InitialChecklistDocuments, excerpts: EvidenceText,
) -> None:
    current = _deadlines(documents.noticeVersionId, documents.current, documents.attachments, excerpts)
    _validate_item_deadlines(items, current)


def validate_notice_deadline_changes(result: RevisionResult, documents: RevisionDocuments, excerpts: EvidenceText) -> None:
    previous = _deadlines(documents.fromVersionId, documents.previous, documents.attachments, excerpts)
    current = _deadlines(documents.toVersionId, documents.current, documents.attachments, excerpts)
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
            and (updated_positions.intersection(change.newItemPositions)
                 or (kind == "official" and not change.newItemPositions))
            and _cites_date(change.beforeEvidence, before, documents.fromVersionId)
            and _cites_date(change.afterEvidence, after, documents.toVersionId)
        ]
        expected = after[0].time.strftime("%Y-%m-%d %H:%M:%S %z")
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

    _validate_item_deadlines(result.checklistItems, current)

    # The bid timestamp alone cannot change a document-specific deadline.
    # An unchanged filing date can still be grounded in the earlier notice.
    if "official" not in current:
        return
    prior_by_id = {old.id: old for old in previous_items}
    for item in result.checklistItems:
        if item.dueAt is None or not filing_subjects(item.title, item.requiredDocuments):
            continue
        latest = [ref for ref in item.evidence if ref.noticeVersionId == documents.toVersionId]
        if not latest or not all(map(_is_official_deadline, latest)):
            continue
        prior = prior_by_id.get(item.previousItemId) if item.previousItemId is not None else None
        if prior and prior.dueAt == item.dueAt and any(
            not _is_official_deadline(ref) and ref in prior.evidence for ref in item.evidence
        ):
            continue
        if not any(
            kind != "official" and _matches_kind(item, kind, previous)
            and rows[0].time == item.dueAt and _cites_date(item.evidence, rows, documents.fromVersionId)
            for kind, rows in previous.items()
        ):
            raise ValueError("공식 입찰 마감 정보만으로 개별 서류의 제출 기한을 변경할 수 없습니다.")
