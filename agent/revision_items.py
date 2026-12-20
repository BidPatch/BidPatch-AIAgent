"""Assemble revision drafts from verified prior rows, then check their dispositions."""

from __future__ import annotations

from .contracts import ChecklistItem, RevisionResult, StoredChecklist, StoredChecklistItem
from .evidence import DraftItem, Quote, ReadBlock, RevisionDraft
from .validation import ValidationIssue


def _conflict(message: str, *, position=None, index=None) -> ValidationIssue:
    return ValidationIssue("DUPLICATE_DISPOSITION", message, position=position, index=index)


def expand_carried(
    draft: RevisionDraft, previous: StoredChecklist | None, stored: dict[str, ReadBlock]
) -> RevisionDraft:
    """Resolve ID-only rows before assigning evidence paths. Never synthesize unread P IDs."""
    if not draft.carriedItems:
        return draft
    ready = previous is not None and previous.status == "READY"
    if not ready or previous.noticeVersionId != draft.fromVersionId:
        raise ValidationIssue("SOURCE_MISMATCH", "유지할 직전 체크리스트를 확인할 수 없습니다.")
    originals = {item.id: (index, item) for index, item in enumerate(previous.items, 1)}
    if len(originals) != len(previous.items):
        raise _conflict("이전 요건 ID가 중복되었습니다.")
    changed_ids = {old for change in draft.changes for old in change.previousItemIds}
    changed_positions = {pos for change in draft.changes for pos in change.newItemPositions}
    rows = list(draft.checklistItems)
    used = {item.previousItemId for item in rows}
    for link in draft.carriedItems:
        key, position = link.previousItemId, link.position
        if key in used or key in changed_ids or position in changed_positions:
            raise _conflict("같은 요건을 유지하면서 중복 처리할 수 없습니다.", position=position)
        if key not in originals:
            raise ValidationIssue("SOURCE_MISMATCH", "확인되지 않은 이전 요건입니다.", position=position)
        used.add(key)
        index, item = originals[key]
        quotes = []
        for offset, ref in enumerate(item.evidence, 1):
            block_id = f"P{index}.{offset}"
            block = stored.get(block_id)
            if block is None or block.source != "stored" or block.owner != key or block.original != ref:
                raise ValidationIssue("PREVIOUS_ITEM_UNREAD", "이전 요건의 저장 근거를 확인할 수 없습니다.",
                                      position=position)
            quotes.append(Quote(blockId=block_id, excerpt=ref.excerpt))
        if not quotes:
            raise ValidationIssue("EMPTY_EVIDENCE", "유지 요건에 저장된 근거가 없습니다.", position=position)
        rows.append(DraftItem(**item.model_dump(exclude={"id", "position", "previousItemId", "evidence"}),
                              position=position, previousItemId=key, evidence=quotes))
    rows.sort(key=lambda item: item.position)
    if [item.position for item in rows] != list(range(1, len(rows) + 1)):
        raise _conflict("유지와 수정 요건을 합친 position은 1부터 연속이어야 합니다.")
    return draft.model_copy(update={"checklistItems": rows, "carriedItems": []})


def _content(item: ChecklistItem) -> tuple:
    def normalized(value: str | None):
        return " ".join(value.split()) if value is not None else None

    return (normalized(item.title), normalized(item.applicability),
            tuple(map(normalized, item.requiredDocuments)), normalized(item.criteria),
            item.dueAt, normalized(item.submissionMethod))


def _restore_legacy(item: ChecklistItem, previous: StoredChecklistItem) -> ChecklistItem:
    if _content(item) != _content(previous):
        raise ValidationIssue("CHANGE_LINK_MISSING",
                              f"이전 요건 '{previous.id}'의 수정에는 이전·최신 공고 근거와 연결된 변경 내역이 필요합니다.",
                              position=item.position)
    # A legacy response can add a fresh corroborating citation. It cannot
    # replace a single stored citation, even with a real quote from another row.
    if not previous.evidence or not all(ref in item.evidence for ref in previous.evidence):
        raise ValidationIssue("CARRIED_EVIDENCE_CHANGED", "유지한 이전 요건의 저장 근거가 변경되었습니다.",
                              position=item.position)
    return ChecklistItem(**previous.model_dump(exclude={"id", "position", "previousItemId", "evidence"}),
                         position=item.position, previousItemId=previous.id, evidence=item.evidence)


def restore_previous_items(result: RevisionResult, previous: dict[str, StoredChecklistItem]) -> RevisionResult:
    """Track a single disposition per original ID. Repeated evidence for the same update is allowed."""
    successors = {item.previousItemId: item.position for item in result.checklistItems if item.previousItemId}
    items = {item.position: item for item in result.checklistItems}
    removed: set[str] = set()
    mapped: dict[str, frozenset[int]] = {}
    sources: dict[int, frozenset[str]] = {}
    merged: set[int] = set()
    for index, change in enumerate(result.changes):
        ids, positions = frozenset(change.previousItemIds), frozenset(change.newItemPositions)
        if change.kind == "REMOVED":
            if removed & ids:
                raise _conflict("이전 요건을 중복 철회할 수 없습니다.", index=index)
            removed.update(ids)
        elif change.kind == "ADDED" and any(items[pos].previousItemId for pos in positions):
            raise _conflict("신규 요건은 이전 체크리스트 항목을 대체할 수 없습니다.", index=index)
        elif change.kind == "UPDATED" and ids and change.beforeEvidence and change.afterEvidence:
            # A shared change can reference many one-to-one links explicitly.
            # Never assign every input to every output of a many-to-many group.
            if not positions:
                raise ValidationIssue("CHANGE_LINK_MISSING", "수정한 이전 요건에 최신 위치가 필요합니다.", index=index)
            paired = len(ids) == len(positions) and {successors.get(key) for key in ids} == positions
            if not paired and (len(ids) > 1 and len(positions) > 1):
                raise _conflict("복수 요건 사이의 변경 관계를 개별 그룹으로 구분해 주세요.", index=index)
            if not paired and len(ids) == 1:
                if len(positions) == 1:
                    raise ValidationIssue("PREVIOUS_ITEM_OMITTED", "이전 체크리스트 요건의 처리 결과가 누락되었습니다.",
                                          index=index)
                if ids & successors.keys():
                    raise _conflict("분할한 항목에는 이전 ID를 따로 유지할 수 없습니다.", index=index)
            if not paired and len(ids) > 1:
                # Normalize old merged drafts that also named a representative ID.
                merged.update(positions)
                if any(successors[key] not in positions for key in ids & successors.keys()):
                    raise _conflict("병합된 요건이 다른 항목에 중복 연결되었습니다.", index=index)
            for key in ids:
                targets = frozenset([successors[key]]) if paired else positions
                if mapped.setdefault(key, targets) != targets:
                    raise _conflict("같은 이전 항목의 수정 결과가 서로 다릅니다.", index=index)
            for pos in positions:
                owners = frozenset([items[pos].previousItemId]) if paired else ids
                if sources.setdefault(pos, owners) != owners:
                    raise _conflict("한 위치에 서로 다른 변경 그룹이 연결되었습니다.", position=pos)
    if removed & (successors.keys() | mapped.keys()):
        raise _conflict("같은 이전 요건을 철회하면서 유지하거나 수정할 수 없습니다.")
    missing = previous.keys() - successors.keys() - mapped.keys() - removed
    if missing:
        raise ValidationIssue("PREVIOUS_ITEM_OMITTED",
                              f"이전 체크리스트 요건의 처리 결과가 누락되었습니다. 항목 ID: {', '.join(sorted(missing))}")
    restored = []
    for item in result.checklistItems:
        if item.position in merged:
            # A merged row has no single owner in the stored checklist. Earlier
            # quotations belong on the change, where all owners are retained.
            if any(ref.noticeVersionId not in {result.fromVersionId, result.toVersionId} for ref in item.evidence):
                raise ValidationIssue("SOURCE_MISMATCH", "병합한 요건의 과거 인용은 변경 전 근거에 연결해야 합니다.",
                                      position=item.position)
            item = item.model_copy(update={"previousItemId": None})
        elif item.previousItemId and item.previousItemId not in mapped:
            item = _restore_legacy(item, previous[item.previousItemId])
        restored.append(item)
    return result.model_copy(update={"checklistItems": restored})
