"""Bind cited filing times to their source, task and channel."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Literal

from pydantic import Field

from .analysis import Snapshot, prepare_document_for_reading
from .citations import contains_quote, quotes_overlap
from .contracts import ChecklistItem, NoticeEvidence, Position, StoredChecklistItem, WireModel
from .deadline_text import FilingDate, cites_time, filing_channel, filing_dates, filing_subjects
from .notice_loader import BID_DEADLINE_LOCATION
from .notice_result_validation import EvidenceText
from .validation import ValidationIssue


class DeadlineBinding(WireModel):
    """Model-only hints. References index the item's evidence, starting at one."""

    task: Literal["price", "proposal", "registration", "joint", "documents"]
    channel: Literal["electronic", "visit", "manual", "unspecified"]
    role: Literal["end"]
    scopeRefs: list[Position] = Field(min_length=1)
    timeRefs: list[Position] = Field(min_length=1)


@dataclass(frozen=True)
class Scope:
    task: str
    channel: str

    @property
    def key(self) -> str:
        return self.task if self.channel == "unspecified" else f"{self.task}:{self.channel}"


ELECTRONIC_BID = Scope("price", "electronic")


@dataclass(frozen=True)
class Deadline:
    version: str
    source: Literal["official", "body", "attachment"]
    scope: Scope
    time: datetime
    location: str
    date_text: str
    attachment_id: str | None
    start_at: date | None
    precision: str
    scope_location: str
    heading: str
    block: str
    end_offset: int
    window: str

    def cites(self, ref: NoticeEvidence) -> bool:
        if (ref.noticeVersionId, ref.attachmentId, ref.location) != (self.version, self.attachment_id, self.location):
            return False
        quote = " ".join(ref.excerpt.split())
        literal = " ".join(self.date_text.split())
        if not cites_time(quote, literal):
            return False
        # Two unrelated filings in one page can end at the same instant. The
        # quotation must actually cover this occurrence of the timestamp.
        start = self.block.find(quote)
        earliest = self.end_offset - min(len(literal), len(quote))
        return (0 <= start <= earliest and self.end_offset <= start + len(quote)
                and self.block.find(quote, start + 1) == -1)

    def cites_scope(self, ref: NoticeEvidence) -> bool:
        if (self.source == "official" or self.version != ref.noticeVersionId
                or self.attachment_id != ref.attachmentId or self.scope_location != ref.location):
            return False
        return (self.scope.task in filing_subjects(ref.excerpt, [])
                and (contains_quote(ref.excerpt, self.heading) or contains_quote(self.heading, ref.excerpt)
                     or (self.scope_location == self.location
                         and quotes_overlap(self.block, self.heading, ref.excerpt))))


Schedule = dict[Scope, list[Deadline]]


def _row(field: FilingDate, version: str, attachment: str | None, text: str) -> Deadline | None:
    official = attachment is None and field.location == BID_DEADLINE_LOCATION
    if not field.subject and not official:
        return None
    if field.value is None:
        raise ValidationIssue("DEADLINE_VALUE_MISMATCH", "제출 마감일시를 정확하게 판독할 수 없습니다.")
    if not isinstance(field.value, datetime):
        return None
    source = "official" if official else "body" if attachment is None else "attachment"
    scope = ELECTRONIC_BID if official else Scope(field.subject, field.channel)
    return Deadline(version, source, scope, field.value, field.location, field.literal, attachment,
                    field.start_at, field.precision, field.scope_location or field.location, field.heading,
                    " ".join(text.split()), field.end_offset, field.field_text)


def _group(rows: list[Deadline]) -> Schedule:
    """Reconcile sources for the same task. Do not collapse different filing methods."""
    groups: Schedule = defaultdict(list)
    for row in rows:
        groups[row.scope].append(row)
    for scope in list(groups):
        if scope.channel != "unspecified":
            continue
        explicit = [key for key in groups if key.task == scope.task and key != scope]
        if len(explicit) == 1 and any(row.source != "official" for row in groups[explicit[0]]):
            groups[explicit[0]].extend(replace(row, scope=explicit[0]) for row in groups.pop(scope))
    for group in groups.values():
        if conflicting_times(group) and len({(row.attachment_id, row.source) for row in group}) > 1:
            raise ValidationIssue("DEADLINE_SOURCE_CONFLICT", "같은 업무의 제출 마감일이 공고 자료마다 다릅니다.")
    return dict(groups)


def conflicting_times(rows: list[Deadline]) -> bool:
    return (len({row.time for row in rows}) > 1
            or len({row.start_at for row in rows if isinstance(row.start_at, datetime)}) > 1)


def read_schedule(
    version: str, snapshot: Snapshot, attachments: dict[str, str | None], excerpts: EvidenceText,
) -> Schedule:
    """Only use text actually read. A missing/partial block breaks heading adjacency."""
    rows = []
    for document in snapshot.documents:
        attachment = attachments[document.document_id]
        blocks = [
            (block.locator, excerpts.get((version, attachment, block.locator), ""))
            for block in prepare_document_for_reading(document).blocks
        ]
        for field in filing_dates(blocks):
            if row := _row(field, version, attachment, excerpts[version, attachment, field.location]):
                rows.append(row)
    return _group(rows)


def add_stored_dates(
    schedule: Schedule, items: list[StoredChecklistItem], versions: set[str],
) -> Schedule:
    """Earlier READY evidence can survive a partial previous notice.

    Do not stitch excerpt fragments together as though they were adjacent in
    the source. A current/previous reference always requires the actual block.
    """
    extra = []
    for item in items:
        for ref in item.evidence:
            if ref.noticeVersionId in versions:
                continue
            for field in filing_dates([(ref.location, ref.excerpt)]):
                row = _row(field, ref.noticeVersionId, ref.attachmentId, ref.excerpt)
                if row and row.scope not in schedule and row.time == item.dueAt and row not in extra:
                    extra.append(row)
    return schedule | _group(extra)


def cites_rows(
    refs: list[NoticeEvidence], rows: list[Deadline], *, require_body: bool = True, require_window: bool = False,
) -> bool:
    """A published bid timestamp corroborates the electronic bid only."""
    if require_window and not any(row.start_at is not None and row.cites(ref)
                                  and contains_quote(ref.excerpt, row.window) for row in rows for ref in refs):
        return False
    cited = {row.source for row in rows if any(row.cites(ref) for ref in refs)}
    if any(row.source == "official" for row in rows) and "official" not in cited:
        return False
    return bool(cited - {"official"}) if require_body else bool(cited)


def _channel_matches(channel: str, target: str) -> bool:
    return "unspecified" in {target, channel} or target == channel or {target, channel} == {"visit", "manual"}


def _relative_scope(text: str, targets: set[str], source: str) -> bool:
    """A cross-reference must name the other filing and the applicable obligation."""
    terms = filing_subjects(text, [])
    return (source in terms and bool((terms - {source}) & targets) and bool(re.search(
        r"(?:제출|접수)\s*시(?:\s|에)|(?:기한|마감|일시|기간|일정|제출일|접수일).{0,35}동일|"
        r"같은\s*기한|동시\s*제출|함께\s*제출", text
    )))


def _compatible(item: ChecklistItem, scope: Scope, schedule: Schedule, refs: list[NoticeEvidence]) -> bool:
    channel = filing_channel(item.submissionMethod or "")
    if channel == "unspecified":
        channel = filing_channel(item.title)
    targets = filing_subjects(item.title, [])
    if not _channel_matches(channel, scope.channel):
        return False
    if not targets or scope.task in targets:
        return True
    if scope.task == "documents" and targets & {"proposal", "price"}:
        return not any(key.task in targets and _channel_matches(channel, key.channel) for key in schedule)
    return any(_relative_scope(ref.excerpt, targets, scope.task)
               and any(ref.noticeVersionId == row.version for row in schedule[scope]) for ref in refs)


def _explicit_binding(
    item: ChecklistItem, binding: DeadlineBinding, rows: list[Deadline], refs: list[NoticeEvidence],
) -> bool:
    numbers = binding.scopeRefs + binding.timeRefs
    if (max(numbers) > len(item.evidence)
            or any(len(set(group)) != len(group) for group in (binding.scopeRefs, binding.timeRefs))):
        return False
    subjects = [item.evidence[n - 1] for n in binding.scopeRefs]
    times = [item.evidence[n - 1] for n in binding.timeRefs]
    if any(ref not in refs for ref in subjects + times):
        return False
    if not cites_rows(times, rows) or not all(any(row.cites(ref) for row in rows) for ref in times):
        return False
    source = rows[0].scope
    if source == Scope(binding.task, binding.channel):
        return all(any(row.cites_scope(ref) and any(row.cites(time) for time in times) for row in rows)
                   for ref in subjects)
    # A manual copy may be expressly due with the proposal. The scope
    # citation must itself establish the relationship and channel.
    return (binding.task != source.task and _channel_matches(binding.channel, source.channel)
            and all(ref.noticeVersionId == times[0].noticeVersionId
                    and _relative_scope(ref.excerpt, {binding.task}, source.task)
                    and _channel_matches(filing_channel(ref.excerpt), binding.channel)
                    for ref in subjects))


def cited_scopes(
    item: ChecklistItem, schedule: Schedule, refs: list[NoticeEvidence], binding: DeadlineBinding | None = None,
) -> set[Scope]:
    """Find candidates by the source of the quote, never by the proposed dueAt."""
    scopes = {
        scope for scope, rows in schedule.items()
        if any(row.source != "official" and any(row.cites(ref) for ref in refs) for row in rows)
        and _compatible(item, scope, schedule, refs)
    }
    targets = filing_subjects(item.title, [])
    if len({scope.task for scope in scopes if scope.task in targets}) > 1 and len(
        {schedule[scope][0].time for scope in scopes if scope.task in targets}
    ) > 1:
        # An explicit hint cannot combine independent deadlines into one value.
        return scopes
    if binding is not None:
        return {scope for scope in scopes if _explicit_binding(item, binding, schedule[scope], refs)}
    if len(scopes) > 1:
        # A co-labelled submission (e.g. the proposal and sealed price) is a
        # single window. Resolve it by task hints, never by time coincidence.
        hints = filing_subjects(item.title, item.requiredDocuments)
        preferred = {scope for scope in scopes if scope.task in hints}
        if preferred:
            scopes = preferred
        if len(scopes) > 1:
            common = None
            for scope in scopes:
                cited = {(row.version, row.attachment_id, row.location, row.heading, row.date_text)
                         for row in schedule[scope] if any(row.cites(ref) for ref in refs)}
                common = cited if common is None else common & cited
            if common:
                return {min(scopes, key=lambda scope: (scope.task != "proposal", scope.key))}
    return scopes


def has_cited_time(refs: list[NoticeEvidence], schedule: Schedule) -> bool:
    return any(row.cites(ref) for rows in schedule.values() for row in rows for ref in refs)


def has_unscoped_time(refs: list[NoticeEvidence]) -> bool:
    return any(isinstance(field.value, datetime) and not field.subject
               for ref in refs for field in filing_dates([(ref.location, ref.excerpt)]))
