import unittest
from datetime import datetime

from agent.analysis import AnalysisRequest, Document, DocumentBlock, DocumentReader, Snapshot
from agent.contracts import ChecklistItem, NoticeEvidence, RevisionChange, RevisionResult, StoredChecklist, StoredChecklistItem
from agent.notice_loader import RevisionDocuments
from agent.revision import _validate_result


class RevisionDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.documents, self.reader = self.schedule_pair(
            "3. 입찰서류 제출\n3-1. 제출기간 : 2026. 5. 20.(수) ~ 5. 22.(금) 17:00",
            "입찰서류 제출기간 2026. 5. 25.(월) ~ 5. 27.(수) 17:00",
        )
        before = NoticeEvidence(noticeVersionId="original", attachmentId=None, location="3쪽",
                                excerpt="5. 22.(금) 17:00")
        after = NoticeEvidence(noticeVersionId="revised", attachmentId=None, location="3쪽",
                               excerpt="5. 27.(수) 17:00")
        self.item = ChecklistItem(
            title="기술제안서 제출", applicability=None, requiredDocuments=["기술제안서"], criteria=None,
            dueAt=datetime.fromisoformat("2026-05-27T17:00:00+09:00"), submissionMethod=None,
            evidence=[after], position=1, previousItemId=None,
        )
        self.change = RevisionChange(
            category="DEADLINE", kind="UPDATED", summary="제출 마감이 5월 27일 17시로 연장되었습니다.",
            beforeEvidence=[before], afterEvidence=[after], previousItemIds=[], newItemPositions=[1],
        )
        self.result = RevisionResult(fromVersionId="original", toVersionId="revised", changes=[self.change],
                                     checklistItems=[self.item], submissionUnits=[])

    def schedule_pair(self, before, after):
        previous = Snapshot(notice_number="case", revision="000", documents=[
            Document(document_id="body-before", name="최초 공고문", blocks=[DocumentBlock(locator="3쪽", text=before)]),
        ])
        current = Snapshot(notice_number="case", revision="001", documents=[
            Document(document_id="body-after", name="정정 공고문", blocks=[DocumentBlock(locator="3쪽", text=after)]),
        ])
        documents = RevisionDocuments(
            fromVersionId="original", toVersionId="revised", previous=previous, current=current,
            attachments={"body-before": None, "body-after": None},
        )
        reader = DocumentReader(AnalysisRequest(previous=previous, current=current))
        reader.read_document("previous", "body-before")
        reader.read_document("current", "body-after")
        return documents, reader

    def test_requires_both_change_record_and_latest_due_time(self):
        _validate_result(self.result, self.documents, self.reader)
        for updates in (
            {"changes": [], "checklistItems": []},
            {"changes": []},
            {"checklistItems": [self.item.model_copy(update={"dueAt": datetime.fromisoformat("2026-05-22T17:00:00+09:00")})]},
            {"checklistItems": [self.item.model_copy(update={"title": "공동수급협정서 제출"})]},
            {"changes": [self.change.model_copy(update={"beforeEvidence": []})]},
        ):
            with self.subTest(updates=updates), self.assertRaisesRegex(ValueError, "제출 마감 변경"):
                _validate_result(self.result.model_copy(update=updates), self.documents, self.reader)

    def test_unchanged_partial_and_ambiguous_notices_allow_no_dated_change(self):
        main = "제안서 제출 마감은 2026년 12월 15일 17:00입니다."
        empty = self.result.model_copy(update={"changes": [], "checklistItems": []})
        for after in (
            main,
            "가격입찰서 제출 마감은 2026년 12월 18일 17:00입니다.",
            "제안서 평가 일정 2026년 12월 18일 17:00",
            "제안서 제출 마감은 12월 18일 17:00입니다.",
            "제안서 제출 마감 2026.12.18. 17:00\n제안서 제출 마감 2026.12.19. 17:00",
        ):
            with self.subTest(after=after):
                documents, reader = self.schedule_pair(main, after)
                _validate_result(empty, documents, reader)

    def test_matches_time_even_when_model_represents_it_in_utc(self):
        utc = datetime.fromisoformat("2026-05-27T08:00:00+00:00")
        item = self.item.model_copy(update={"dueAt": utc})
        _validate_result(self.result.model_copy(update={"checklistItems": [item]}), self.documents, self.reader)

    def test_correct_new_item_cannot_mask_stale_deadline_on_existing_linked_item(self):
        old = StoredChecklistItem(
            **self.item.model_dump(exclude={"dueAt", "evidence"}), id="proposal-v1",
            dueAt=datetime.fromisoformat("2026-05-22T17:00:00+09:00"), evidence=self.change.beforeEvidence,
        )
        checklist = StoredChecklist(id="previous", noticeVersionId="original", status="READY", items=[old])
        documents = self.documents.model_copy(update={"previousChecklist": checklist})
        stale = self.item.model_copy(update={"position": 2, "previousItemId": old.id,
                                            "dueAt": old.dueAt, "evidence": old.evidence})
        invalid = self.result.model_copy(update={"checklistItems": [self.item, stale]})
        with self.assertRaisesRegex(ValueError, "proposal-v1.*새 제출 마감"):
            _validate_result(invalid, documents, self.reader, read_previous_item_ids={old.id})

        item = self.item.model_copy(update={"previousItemId": old.id})
        change = self.change.model_copy(update={"previousItemIds": [old.id]})
        fixed = self.result.model_copy(update={"checklistItems": [item], "changes": [change]})
        _validate_result(fixed, documents, self.reader, read_previous_item_ids={old.id})

    def test_explicit_proposal_deadline_takes_precedence_over_the_general_submission_date(self):
        labels = ("입찰서류 제출 마감", "제안서 제출 마감")
        original = [f"{label} 2026.12.15. 17:00" for label in labels]
        revised = [f"{label} 2026.12.{day}. 17:00" for label, day in zip(labels, (18, 19), strict=True)]
        documents, reader = self.schedule_pair("\n".join(original), "\n".join(revised))
        previous_evidence = [self.change.beforeEvidence[0].model_copy(update={"excerpt": line}) for line in original]
        current_evidence = [self.change.afterEvidence[0].model_copy(update={"excerpt": line}) for line in revised]
        old = StoredChecklistItem(
            **self.item.model_dump(exclude={"dueAt", "evidence"}), id="proposal-v1",
            dueAt=datetime.fromisoformat("2026-12-15T17:00:00+09:00"), evidence=[previous_evidence[1]],
        )
        checklist = StoredChecklist(id="previous", noticeVersionId="original", status="READY", items=[old])
        documents = documents.model_copy(update={"previousChecklist": checklist})
        price = self.item.model_copy(update={"title": "가격입찰서 제출", "requiredDocuments": ["가격입찰서"],
                                            "dueAt": datetime.fromisoformat("2026-12-18T17:00:00+09:00"),
                                            "evidence": [current_evidence[0]]})
        proposal = self.item.model_copy(update={"position": 2, "previousItemId": old.id,
                                               "dueAt": datetime.fromisoformat("2026-12-19T17:00:00+09:00"),
                                               "evidence": [current_evidence[1]]})
        changes = [
            self.change.model_copy(update={"newItemPositions": [position], "previousItemIds": ids,
                                           "beforeEvidence": [before], "afterEvidence": [after]})
            for position, ids, before, after in zip((1, 2), ([], [old.id]), previous_evidence, current_evidence, strict=True)
        ]
        result = self.result.model_copy(update={"checklistItems": [price, proposal], "changes": changes})
        _validate_result(result, documents, reader, read_previous_item_ids={old.id})

    def test_recognizes_a_single_exact_korean_deadline(self):
        documents, reader = self.schedule_pair(
            "제안서 제출 마감은 2026년 12월 15일 17:00입니다.",
            "제안서 제출 마감은 2026년 12월 18일 17:00입니다.",
        )
        empty = self.result.model_copy(update={"changes": [], "checklistItems": []})
        with self.assertRaisesRegex(ValueError, "2026-12-18 17:00"):
            _validate_result(empty, documents, reader)
