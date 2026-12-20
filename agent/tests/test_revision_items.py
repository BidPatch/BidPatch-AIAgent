"""The model returns IDs for untouched obligations; only read evidence can be copied."""

import unittest
from unittest.mock import patch

from agent.analysis import Document, DocumentBlock, DocumentReader, Snapshot
from agent.contracts import ChecklistItem, NoticeEvidence, RevisionChange, RevisionResult, StoredChecklist, StoredChecklistItem
from agent.evidence import ReadBlock, RevisionDraft, notice_blocks, resolve_evidence
from agent.notice_loader import RevisionDocuments
from agent.revision import _validate_result
from agent.revision_items import expand_carried
from agent.validation import ValidationIssue


def pair(old, new):
    def snapshot(version, text):
        return Snapshot(notice_number="N", revision=version, documents=[
            Document(document_id=version, name="notice", blocks=[DocumentBlock(locator="1쪽", text=text)])])
    docs = RevisionDocuments(fromVersionId=old, toVersionId=new, previous=snapshot(old, "기술 서류와 가격 서류"),
                             current=snapshot(new, "기술 서류 추가 제출"), attachments={old: None, new: None})
    reader = DocumentReader({"previous": docs.previous, "current": docs.current})
    reader.read_document("previous", old)
    reader.read_document("current", new)
    return docs, reader


def stored(checklist):
    return {f"P{i}.{j}": ReadBlock("stored", ref, owner=row.id)
            for i, row in enumerate(checklist.items, 1) for j, ref in enumerate(row.evidence, 1)}


class RevisionItemTests(unittest.TestCase):
    def setUp(self):
        self.docs, self.reader = pair("v0", "v1")
        self.items = [StoredChecklistItem(
            id=key, previousItemId=None, title=label, position=pos, criteria="서류 제출",
            requiredDocuments=[label], applicability=None, dueAt=None, submissionMethod=None, evidence=[
                NoticeEvidence(noticeVersionId="v0", attachmentId=None, location="1쪽", excerpt=label)])
            for pos, (key, label) in enumerate([("A", "기술 서류"), ("B", "가격 서류")], 1)]
        self.prev = StoredChecklist(id="old", noticeVersionId="v0", status="READY", items=self.items)
        self.docs.previousChecklist = self.prev
        self.blocks = stored(self.prev)
        self.draft = RevisionDraft(
            fromVersionId="v0", toVersionId="v1", submissionUnits=[], checklistItems=[], changes=[],
            carriedItems=[dict(previousItemId="A", position=2), dict(previousItemId="B", position=1)])
        self.repair = self.enterContext(patch("agent.evidence.request_repair", side_effect=AssertionError("repair")))

    def result(self):
        expanded = expand_carried(self.draft, self.prev, self.blocks)
        return RevisionResult.model_validate(resolve_evidence(expanded, self.blocks, "offline"))

    def verify(self, result):
        return _validate_result(result, self.docs, self.reader, read_previous_item_ids={"A", "B"})

    def test_restore_order_links_and_second_revision_from_json(self):
        with patch("agent.evidence.observe.linked") as linked:
            order = self.verify(self.result())
        self.assertEqual([(c.args[0], c.args[1]) for c in linked.call_args_list],
                         [("checklistItems[0].evidence[0]", "P2.1"), ("checklistItems[1].evidence[0]", "P1.1")])
        self.assertEqual([i.previousItemId for i in order.checklistItems], ["B", "A"])
        for private in ("carriedItems", "deadlineBinding", "blockId"):
            self.assertNotIn(private, order.model_dump_json())
        saved = StoredChecklist(id="again", noticeVersionId="v1", status="READY", items=[
            StoredChecklistItem(id="new" + item.previousItemId, **item.model_dump()) for item in order.checklistItems])
        docs, reader = pair("v1", "v2")
        docs.previousChecklist = StoredChecklist.model_validate_json(saved.model_dump_json())
        blocks = stored(docs.previousChecklist)
        draft = RevisionDraft(fromVersionId="v1", toVersionId="v2", changes=[], submissionUnits=[], checklistItems=[],
                              carriedItems=[dict(previousItemId=i.id, position=i.position) for i in saved.items])
        materialized = expand_carried(draft, docs.previousChecklist, blocks)
        final = RevisionResult.model_validate(resolve_evidence(materialized, blocks, "offline"))
        final = _validate_result(final, docs, reader, read_previous_item_ids={"newA", "newB"})
        self.assertEqual(final.checklistItems[0].evidence, self.items[1].evidence)
        self.assertEqual(final.checklistItems[0].previousItemId, "newB")
        self.assertEqual(final.checklistItems[0].evidence[0].noticeVersionId, "v0")
        self.repair.assert_not_called()

    def test_owner_and_delivery_check_before_any_restoration(self):
        fake = ReadBlock("stored", self.items[0].evidence[0], owner="B")
        for blocks in ({}, {**self.blocks, "P1.1": fake}):
            with self.subTest(), self.assertRaises(ValidationIssue) as error:
                expand_carried(self.draft, self.prev, blocks)
            self.assertEqual(error.exception.reason_code, "PREVIOUS_ITEM_UNREAD")
        with self.assertRaises(ValidationIssue):
            expand_carried(self.draft, None, self.blocks)
        with self.assertRaises(ValidationIssue):
            resolve_evidence(self.draft, self.blocks, "offline")

    def test_duplicate_gapped_or_withdrawn_rows_cannot_be_carried(self):
        for key, pos in (("B", 2), ("A", 1), ("A", 3)):
            draft = self.draft.model_copy(deep=True)
            draft.carriedItems[0].previousItemId = key
            draft.carriedItems[0].position = pos
            with self.assertRaises(ValidationIssue):
                expand_carried(draft, self.prev, self.blocks)
        for kind in ("REMOVED", "UPDATED"):
            change = dict(category="DOCUMENT", kind=kind, summary="철회", previousItemIds=["A"], newItemPositions=[],
                          beforeEvidence=[], afterEvidence=[dict(blockId="B2.1", excerpt="기술 서류")])
            draft = RevisionDraft.model_validate({**self.draft.model_dump(), "changes": [change]})
            with self.assertRaises(ValidationIssue):
                expand_carried(draft, self.prev, self.blocks)

    def test_spacing_only_restores_original_but_real_quote_swap_fails(self):
        result = self.result()
        result.checklistItems[0].title = "가격   서류"
        self.assertEqual(self.verify(result).checklistItems[0].title, "가격 서류")
        result.checklistItems[0].evidence = self.items[0].evidence
        with self.assertRaises(ValidationIssue) as error:
            self.verify(result)
        self.assertEqual(error.exception.reason_code, "CARRIED_EVIDENCE_CHANGED")

    def test_mixed_v2_order_cites_current_and_stored_blocks_at_final_indices(self):
        new = {"blockId": "B2.1", "excerpt": "기술 서류 추가 제출"}
        change = dict(category="DOCUMENT", kind="UPDATED", summary="기술 서류 추가", previousItemIds=["A"],
                      newItemPositions=[2], beforeEvidence=[dict(blockId="P1.1", excerpt="기술 서류")],
                      afterEvidence=[new])
        row = {**self.items[0].model_dump(exclude={"id"}), "position": 2, "previousItemId": "A",
               "criteria": new["excerpt"], "evidence": [new]}
        draft = RevisionDraft(fromVersionId="v0", toVersionId="v1", changes=[change, dict(change, category="REQUIREMENT")],
                              checklistItems=[row], submissionUnits=[], carriedItems=[dict(position=1, previousItemId="B")])
        combined = expand_carried(draft, self.prev, self.blocks)
        blocks = self.blocks | notice_blocks(self.reader, {"previous": "v0", "current": "v1"}, self.docs.attachments)
        with patch("agent.evidence.observe.linked") as linked:
            result = self.verify(RevisionResult.model_validate(resolve_evidence(combined, blocks, "offline")))
        self.assertEqual([c.args[1] for c in linked.call_args_list][:2], ["P2.1", "B2.1"])
        self.assertEqual([item.previousItemId for item in result.checklistItems], ["B", "A"])
        self.assertEqual(len(result.changes), 2)

    def test_merge_does_not_orphan_a_historical_quote_from_a_representative_id(self):
        result = self.result()
        older = self.items[0].evidence[0].model_copy(update={"noticeVersionId": "v-1"})
        self.items[0].evidence.append(older)
        after = NoticeEvidence(noticeVersionId="v1", attachmentId=None, location="1쪽", excerpt="기술 서류 추가 제출")
        result.checklistItems = [result.checklistItems[1].model_copy(update={"position": 1, "evidence": [after, older]})]
        result.changes = [RevisionChange(category="REQUIREMENT", kind="UPDATED", summary="요건 통합",
                                         previousItemIds=["A", "B"], newItemPositions=[1],
                                         beforeEvidence=[older, self.items[1].evidence[0]], afterEvidence=[after])]
        with self.assertRaises(ValidationIssue) as issue:
            self.verify(result)
        self.assertEqual(issue.exception.reason_code, "SOURCE_MISMATCH")
        result.checklistItems[0].evidence = [after]
        self.assertIsNone(self.verify(result).checklistItems[0].previousItemId)

    def test_explicit_merge_requires_one_successor_and_ambiguous_group_is_rejected(self):
        after = NoticeEvidence(noticeVersionId="v1", attachmentId=None, location="1쪽", excerpt="기술 서류 추가 제출")
        merged = ChecklistItem(**self.items[0].model_dump(exclude={"id", "evidence"}), evidence=[after])
        change = RevisionChange(category="REQUIREMENT", kind="UPDATED", summary="요건 통합", previousItemIds=["A", "B"],
                                newItemPositions=[1], beforeEvidence=[i.evidence[0] for i in self.items],
                                afterEvidence=[after])
        result = self.result().model_copy(update={"changes": [change], "checklistItems": [merged]})
        self.assertIsNone(self.verify(result).checklistItems[0].previousItemId)
        change.newItemPositions.append(2)
        result.checklistItems.append(merged.model_copy(update={"position": 2}))
        with self.assertRaisesRegex(ValidationIssue, "그룹"):
            self.verify(result)
