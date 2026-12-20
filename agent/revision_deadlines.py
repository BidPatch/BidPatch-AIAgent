"""Check actual notice schedules independently of the changes proposed by the model."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from .analysis import Snapshot
from .contracts import ChecklistItem, NoticeEvidence, RevisionChange, RevisionResult, StoredChecklistItem
from .deadline_binding import (
    Deadline, DeadlineBinding, Schedule, Scope, add_stored_dates,
    cited_scopes, cites_rows, conflicting_times, has_cited_time, has_unscoped_time, read_schedule,
)
from .deadline_text import filing_subjects as filing_subjects, mentions_superseded_time
from .notice_loader import BID_DEADLINE_LOCATION, InitialChecklistDocuments, RevisionDocuments
from .notice_result_validation import EvidenceText
from .validation import ValidationIssue
from .validation_capture import capture_checks


# Compatibility for offline diagnostics. The actual validator groups by Scope,
# with the official source corroborating an electronic bid, never as a task.
def _deadlines(
    version_id: str, snapshot: Snapshot, attachments: dict[str, str | None], excerpts: EvidenceText
) -> dict[str, list[Deadline]]:
    result = {}
    for scope, rows in read_schedule(version_id, snapshot, attachments, excerpts).items():
        for row in rows:
            result.setdefault("official" if row.source == "official" else scope.key, []).append(row)
    return result


def _cites_date(refs: list[NoticeEvidence], rows: list[Deadline], version_id: str) -> bool:
    return any(ref.noticeVersionId == version_id and row.cites(ref) for row in rows for ref in refs)


def _matches_kind(item: ChecklistItem, kind: str, current: dict[str, list[Deadline]]) -> bool:
    schedule: Schedule = {}
    for rows in current.values():
        for row in rows:
            schedule.setdefault(row.scope, []).append(row)
    scopes = cited_scopes(item, schedule, item.evidence)
    return any(scope in scopes and cites_rows(item.evidence, schedule[scope])
               for scope in {row.scope for row in current.get(kind, [])})


@dataclass
class _Report:
    items: list[dict] = field(default_factory=list)
    first: ValidationIssue | None = None

    def record(
        self, item: ChecklistItem | None, code: str | None, message: str, *,
        previous_id: str | None = None, index: int | None = None, **checks: bool | None,
    ) -> None:
        position = item.position if item else None
        values = dict.fromkeys(("scope", "time", "link", "evidence", "criteria"))
        values.update(checks)
        self.items.append({"position": position, "previousItemId": previous_id, "reasonCode": code, "checks": values})
        if code and self.first is None:
            self.first = ValidationIssue(code, message, position=position, index=index)

    def finish(self) -> None:
        checks = {"items": self.items}
        if self.first:
            self.first.checks = checks
            raise self.first
        capture_checks(checks)


def _official(ref: NoticeEvidence) -> bool:
    return ref.attachmentId is None and ref.location == BID_DEADLINE_LOCATION


def _usable(item: ChecklistItem, excerpts: EvidenceText, versions: set[str]) -> list[NoticeEvidence]:
    """Do not let an inline gap prove even a relative deadline or a task label."""
    return [r for r in item.evidence if r.noticeVersionId not in versions
            or (r.noticeVersionId, r.attachmentId, r.location) in excerpts]


def _validate_items(
    report: _Report, items: list[ChecklistItem], current: Schedule, refs_by_position: dict[int, list[NoticeEvidence]],
    bindings: dict[int, DeadlineBinding] | None, *, previous: Schedule | None = None,
) -> None:
    """Even an unchanged or unlinked obligation needs a directly supported deadline."""
    for item in items:
        binding = (bindings or {}).get(item.position)
        if item.dueAt is None and binding is None:
            continue
        refs = refs_by_position[item.position]
        schedule = current
        scopes = cited_scopes(item, schedule, refs, binding)
        if not scopes and previous and not has_cited_time([r for r in refs if not _official(r)], current):
            schedule = previous
            scopes = cited_scopes(item, schedule, refs, binding)
        code = None
        official = any(map(_official, refs))
        message = "공식 입찰 마감 정보만으로 개별 서류의 기한을 지정할 수 없습니다." if official else (
            "제출 마감 변경의 업무와 시각을 확인할 근거가 부족합니다."
        )
        single = len(scopes) == 1
        cited = matches = None
        if not single:
            if has_cited_time(refs, schedule) or has_unscoped_time(refs) or binding is not None:
                code = "DEADLINE_SCOPE_UNRESOLVED"
            else:
                code = "DEADLINE_EVIDENCE_MISSING"
        else:
            scope = next(iter(scopes))
            rows = schedule[scope]
            cited = cites_rows(refs, rows)
            if conflicting_times(rows) or conflicting_times(current.get(scope, [])):
                code = "DEADLINE_SOURCE_CONFLICT"
                message = "같은 업무의 제출 마감이 서로 다릅니다."
            elif not cited:
                code = "DEADLINE_EVIDENCE_MISSING"
            elif item.dueAt is None:
                code = "DEADLINE_VALUE_MISSING"
                matches = False
            else:
                matches = item.dueAt == rows[0].time
                if not matches:
                    code = "DEADLINE_VALUE_MISMATCH"
                    if not official:
                        message = "제출 마감 변경과 체크리스트의 기한이 다릅니다."
        report.record(item, code, message, previous_id=item.previousItemId,
                      scope=single, time=matches, evidence=cited)


def validate_initial_deadlines(
    items: list[ChecklistItem], documents: InitialChecklistDocuments, excerpts: EvidenceText,
    *, bindings: dict[int, DeadlineBinding] | None = None,
) -> None:
    current = read_schedule(documents.noticeVersionId, documents.current, documents.attachments, excerpts)
    report = _Report()
    refs = {item.position: _usable(item, excerpts, {documents.noticeVersionId}) for item in items}
    _validate_items(report, items, current, refs, bindings)
    report.finish()


def _start(rows: list[Deadline]) -> date | None:
    return next((row.start_at for row in rows if isinstance(row.start_at, datetime)),
                next((row.start_at for row in rows if row.start_at is not None), None))


@dataclass(frozen=True)
class _Delta:
    scope: Scope
    before: list[Deadline]
    after: list[Deadline]
    affected: tuple[str, ...]

    @property
    def expected(self) -> str:
        return self.after[0].time.strftime("%Y-%m-%d %H:%M:%S %z")

    def aligned_text(self, item: ChecklistItem) -> bool:
        return not any(
            mentions_superseded_time(text, _start(self.before), _start(self.after), start=True)
            or mentions_superseded_time(text, self.before[0].time, self.after[0].time, start=False)
            for text in (item.criteria, item.submissionMethod, item.title, item.applicability) if text
        )

    @property
    def start_only(self) -> bool:
        return self.before[0].time == self.after[0].time

    def cited(self, change: RevisionChange, *, general: bool = False) -> bool:
        return (cites_rows(change.beforeEvidence, self.before, require_body=not general, require_window=self.start_only)
                and cites_rows(change.afterEvidence, self.after, require_body=not general, require_window=self.start_only))


def _deltas(
    previous: Schedule, current: Schedule, old: list[StoredChecklistItem],
    refs: dict[str, list[NoticeEvidence]],
) -> list[_Delta]:
    """Compute impacts from the two snapshots and READY items before inspecting a draft."""
    prior = {item.id: cited_scopes(item, previous, refs[item.id]) for item in old}
    changes = []
    for scope, before in previous.items():
        after = current.get(scope)
        if not after:
            # A channel may first be spelled out in a revision. Never bridge
            # two different explicit methods or an ambiguous set of methods.
            options = [key for key in current if key.task == scope.task]
            if (len(options) == 1 and "unspecified" in {options[0].channel, scope.channel}
                    and sum(key.task == scope.task for key in previous) == 1
                    and any(row.source != "official" for row in before)
                    and any(row.source != "official" for row in current[options[0]])):
                after = current[options[0]]
        if not after or conflicting_times(before) or conflicting_times(after):
            continue
        first, last = _start(before), _start(after)
        if before[0].time == after[0].time and (first is None or last is None or first == last):
            continue
        affected = tuple(item.id for item in old if scope in prior[item.id])
        changes.append(_Delta(after[0].scope, before, after, affected))
    return changes


def _check_update(
    report: _Report, delta: _Delta, item: ChecklistItem | None, previous_id: str | None,
    changes: list[tuple[int, RevisionChange]], applicable: bool,
) -> None:
    linked = [(i, change) for i, change in changes
              if item and item.position in change.newItemPositions
              and (not previous_id or previous_id in change.previousItemIds)]
    cited = [(i, change) for i, change in linked if delta.cited(change)]
    evidence = bool(item and cites_rows(item.evidence, delta.after, require_window=delta.start_only) and cited)
    value = bool(item and item.dueAt == delta.after[0].time)
    criteria = delta.aligned_text(item) if item else None
    code = None
    message = f"공고 원문에서 확인한 제출 마감 변경({delta.expected})"
    if not linked:
        code = "DEADLINE_LINK_MISSING"
        message += "이 최신 항목에 연결되지 않았습니다."
        if previous_id:
            message += f" 이전 요건 '{previous_id}'에 새 제출 마감을 연결해 주세요."
    elif not applicable:
        code = "DEADLINE_SCOPE_UNRESOLVED"
        message += "의 업무나 제출 방식이 일치하지 않습니다."
    elif not evidence:
        code = "DEADLINE_EVIDENCE_MISSING"
        message += "의 전후 근거가 부족합니다."
    elif item.dueAt is None:
        code = "DEADLINE_VALUE_MISSING"
        message += "이 최신 요건에서 누락되었습니다."
    elif not value or not criteria:
        code = "DEADLINE_VALUE_MISMATCH"
        message += "과 최신 요건의 날짜 또는 시각이 다릅니다."
    report.record(item, code, message, previous_id=previous_id,
                  index=linked[0][0] if linked else None, scope=applicable, time=value,
                  link=bool(linked), evidence=evidence, criteria=criteria)


def validate_notice_deadline_changes(
    result: RevisionResult, documents: RevisionDocuments, excerpts: EvidenceText,
    *, bindings: dict[int, DeadlineBinding] | None = None,
) -> None:
    previous = read_schedule(documents.fromVersionId, documents.previous, documents.attachments, excerpts)
    current = read_schedule(documents.toVersionId, documents.current, documents.attachments, excerpts)
    checklist = documents.previousChecklist
    old = checklist.items if checklist is not None and checklist.status == "READY" else []
    versions = {documents.fromVersionId, documents.toVersionId}
    previous = add_stored_dates(previous, old, versions)
    prior_refs = {item.id: _usable(item, excerpts, versions) for item in old}
    deltas = _deltas(previous, current, old, prior_refs)

    items = result.checklistItems
    refs = {item.position: _usable(item, excerpts, versions) for item in items}
    latest = {item.position: cited_scopes(item, current, refs[item.position], (bindings or {}).get(item.position))
              for item in items}
    updates = [(i, change) for i, change in enumerate(result.changes)
               if change.category == "DEADLINE" and change.kind == "UPDATED"]
    removed = {key for change in result.changes if change.kind == "REMOVED" and change.afterEvidence
               for key in change.previousItemIds}
    report = _Report()
    checked = set()
    for delta in deltas:
        handled = set()
        for key in delta.affected:
            if key in removed:
                continue
            # In a split/merge only the branch responsible for this obligation
            # needs its deadline. A direct carried item must itself be updated.
            linked = {pos for change in result.changes if change.kind == "UPDATED" and key in change.previousItemIds
                      for pos in change.newItemPositions}
            targets = [item for item in items if item.previousItemId == key]
            if not targets:
                targets = [item for item in items if item.position in linked and delta.scope in latest[item.position]]
            for item in targets or [None]:
                applicable = bool(item and latest[item.position] == {delta.scope})
                _check_update(report, delta, item, key, updates, applicable)
                if item:
                    handled.add(item.position)
        for item in items:
            if item.position in handled:
                continue
            scopes = latest[item.position]
            if delta.scope in scopes or (not scopes and delta.before[0].scope in
                                         cited_scopes(item, previous, refs[item.position])):
                _check_update(report, delta, item, item.previousItemId, updates, scopes == {delta.scope})
                handled.add(item.position)
        checked.update(handled)
        if handled or delta.affected:
            continue
        # A notice-only change may have empty links. With a partial READY
        # checklist, unrelated document schedules are outside that item's scope.
        official = any(row.source == "official" for row in delta.after)
        if (not old or official) and not any(
            delta.cited(change, general=True) and not change.previousItemIds and not change.newItemPositions
            for _, change in updates
        ):
            report.record(None, "DEADLINE_LINK_MISSING",
                          f"공고 원문에서 확인한 제출 마감 변경({delta.expected})이 변경 내역에 빠졌습니다.",
                          link=False)
    _validate_items(report, [item for item in items if item.position not in checked], current, refs, bindings,
                    previous=previous)
    report.finish()
