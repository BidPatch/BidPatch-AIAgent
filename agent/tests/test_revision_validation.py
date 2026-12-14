import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent.analysis import AnalysisRequest, Document, DocumentBlock, DocumentReader
from agent.contracts import (
    ChecklistItem,
    NoticeEvidence,
    RevisionChange,
    RevisionResult,
    StoredChecklist,
    StoredChecklistItem,
    SubmissionUnit,
)
from agent.notice_loader import RevisionDocuments
from agent.revision import _validate_result, analyze_revision_documents


class RevisionValidationTests(unittest.TestCase):
    def setUp(self):
        fixture = Path(__file__).parents[1] / "examples" / "notice-change.json"
        self.documents = RevisionDocuments.model_validate_json(fixture.read_text(encoding="utf-8"))
        self.documents.current.documents[0].blocks[0].text = self.documents.previous.documents[0].blocks[0].text
        self.reader = DocumentReader(AnalysisRequest(previous=self.documents.previous, current=self.documents.current))
        evidence = []
        for source, version_id, snapshot in (
            ("previous", self.documents.fromVersionId, self.documents.previous),
            ("current", self.documents.toVersionId, self.documents.current),
        ):
            block = self.reader.read_document(source, snapshot.documents[0].document_id)["blocks"][1]
            evidence.append(NoticeEvidence(
                noticeVersionId=version_id,
                attachmentId=None,
                location=block["locator"],
                excerpt=block["text"],
            ))
        self.before, self.after = evidence
        self.item = ChecklistItem(
            title="웹 접근성 기준 준수",
            applicability=None,
            requiredDocuments=[],
            criteria="KWCAG 2.2 준수",
            dueAt=None,
            submissionMethod=None,
            evidence=[self.after],
            position=1,
            previousItemId=None,
        )
        self.change = RevisionChange(
            category="REQUIREMENT",
            kind="UPDATED",
            summary="웹 접근성 기준이 명시되었다.",
            beforeEvidence=[self.before],
            afterEvidence=[self.after],
            previousItemIds=[],
            newItemPositions=[1],
        )
        self.result = RevisionResult(
            fromVersionId=self.documents.fromVersionId,
            toVersionId=self.documents.toVersionId,
            changes=[self.change],
            checklistItems=[self.item],
            submissionUnits=[],
        )

    def test_rejects_unmatched_excerpt_for_read_locator(self):
        forged = self.after.model_copy(update={"excerpt": "실제 원문에 없는 변경 문구"})
        invalid_unit = SubmissionUnit(unitCode="PROPOSAL", label="제안서", applicability=None, evidence=[forged])
        for update in (
            {"changes": [self.change.model_copy(update={"afterEvidence": [forged]})]},
            {"checklistItems": [self.item.model_copy(update={"evidence": [forged]})]},
            {"submissionUnits": [invalid_unit]},
        ):
            with self.subTest(field=next(iter(update))):
                with self.assertRaises(ValueError):
                    _validate_result(self.result.model_copy(update=update), self.documents, self.reader)

    def test_rejects_unknown_revision_category_and_kind(self):
        for update in ({"category": "ATTACHMENT"}, {"kind": "MADE_UP"}):
            with self.subTest(update=update):
                change = self.change.model_copy(update=update)
                with self.assertRaises(ValueError):
                    _validate_result(self.result.model_copy(update={"changes": [change]}), self.documents, self.reader)

    def test_rejects_whitespace_change_summary(self):
        change = self.change.model_copy(update={"summary": " \n "})
        with self.assertRaisesRegex(ValueError, "요약"):
            _validate_result(self.result.model_copy(update={"changes": [change]}), self.documents, self.reader)

    def test_empty_result_requires_reading_all_attachments(self):
        attachment = Document(
            document_id="current-annex",
            name="참고 첨부",
            blocks=[DocumentBlock(locator="1쪽", text="공고 설명용 참고 자료")],
        )
        current = self.documents.current.model_copy(update={"documents": [*self.documents.current.documents, attachment]})
        documents = self.documents.model_copy(update={
            "current": current,
            "attachments": {**self.documents.attachments, attachment.document_id: "attachment-06"},
        })
        reader = DocumentReader(AnalysisRequest(previous=documents.previous, current=documents.current))
        reader.read_document("previous", documents.previous.documents[0].document_id)
        reader.read_document("current", documents.current.documents[0].document_id)
        empty = self.result.model_copy(update={"changes": [], "checklistItems": []})

        with self.assertRaisesRegex(ValueError, "원문과 첨부"):
            _validate_result(empty, documents, reader)

        reader.read_document("current", attachment.document_id)
        _validate_result(empty, documents, reader)

    def _prior_checklist(self):
        item = self.item.model_copy(update={"evidence": [self.before], "criteria": "접근성 점검"})
        return StoredChecklist(
            id="old_checklist",
            noticeVersionId=self.documents.fromVersionId,
            status="READY",
            items=[StoredChecklistItem(**item.model_dump(), id="old_requirement")],
        )

    def _result_linked_to(self, item_id):
        return self.result.model_copy(update={
            "changes": [self.change.model_copy(update={"previousItemIds": [item_id]})],
            "checklistItems": [self.item.model_copy(update={"previousItemId": item_id})],
        })

    def test_previous_item_links_must_match_the_previous_checklist_and_be_unique(self):
        documents = self.documents.model_copy(update={"previousChecklist": self._prior_checklist()})
        linked = self._result_linked_to("old_requirement")
        unknown = self._result_linked_to("unknown_requirement")
        duplicate = linked.model_copy(update={
            "checklistItems": [linked.checklistItems[0], linked.checklistItems[0].model_copy(update={"position": 2})],
        })
        _validate_result(linked, documents, self.reader, read_previous_item_ids={"old_requirement"})
        for invalid in (unknown, duplicate):
            with self.assertRaises(ValueError):
                _validate_result(invalid, documents, self.reader, read_previous_item_ids={"old_requirement"})
        with self.assertRaises(ValueError):
            _validate_result(linked, self.documents, self.reader, read_previous_item_ids={"old_requirement"})

    def test_single_updated_change_and_new_item_must_link_the_same_previous_item(self):
        checklist = self._prior_checklist()
        unrelated = checklist.items[0].model_copy(update={
            "id": "unrelated_requirement", "title": "가격입찰서 제출", "position": 2,
        })
        documents = self.documents.model_copy(update={
            "previousChecklist": checklist.model_copy(update={"items": [*checklist.items, unrelated]}),
        })
        read_ids = {"old_requirement", unrelated.id}
        linked = self._result_linked_to("old_requirement")
        mismatch = linked.changes[0].model_copy(update={"previousItemIds": [unrelated.id]})
        with self.assertRaisesRegex(ValueError, "이전 요건 ID가 일치하지 않습니다"):
            _validate_result(linked.model_copy(update={"changes": [mismatch]}), documents, self.reader,
                             read_previous_item_ids=read_ids)

        multi_item_change = mismatch.model_copy(update={"previousItemIds": ["old_requirement", unrelated.id]})
        _validate_result(linked.model_copy(update={"changes": [multi_item_change]}), documents, self.reader,
                         read_previous_item_ids=read_ids)

        no_item_link = self.result.model_copy(update={"changes": [mismatch]})
        with self.assertRaisesRegex(ValueError, "처리 결과가 누락"):
            _validate_result(no_item_link, documents, self.reader, read_previous_item_ids=read_ids)

    def test_partial_correction_requires_every_previous_item_to_have_a_disposition(self):
        documents = self.documents.model_copy(update={"previousChecklist": self._prior_checklist()})
        linked = self._result_linked_to("old_requirement")
        unchanged = linked.model_copy(update={"changes": [], "checklistItems": [
            linked.checklistItems[0].model_copy(update={"criteria": "접근성 점검", "evidence": [self.before]})
        ]})
        _validate_result(unchanged, documents, self.reader, read_previous_item_ids={"old_requirement"})

        omitted = self.result.model_copy(update={"changes": [], "checklistItems": []})
        with self.assertRaisesRegex(ValueError, "처리 결과가 누락.*old_requirement"):
            _validate_result(omitted, documents, self.reader, read_previous_item_ids={"old_requirement"})

    def test_one_previous_item_can_be_replaced_by_explicitly_linked_successors(self):
        documents = self.documents.model_copy(update={"previousChecklist": self._prior_checklist()})
        split = self.change.model_copy(update={"previousItemIds": ["old_requirement"], "newItemPositions": [1, 2]})
        second_item = self.item.model_copy(update={"position": 2, "title": "접근성 점검 결과 기록"})
        result = self.result.model_copy(update={"changes": [split], "checklistItems": [self.item, second_item]})
        _validate_result(result, documents, self.reader, read_previous_item_ids={"old_requirement"})
        no_latest_proof = split.model_copy(update={"afterEvidence": []})
        with self.assertRaisesRegex(ValueError, "처리 결과가 누락"):
            _validate_result(result.model_copy(update={"changes": [no_latest_proof]}), documents, self.reader,
                             read_previous_item_ids={"old_requirement"})

    def test_linked_item_cannot_silently_change_previous_requirement_fields(self):
        documents = self.documents.model_copy(update={"previousChecklist": self._prior_checklist()})
        linked = self._result_linked_to("old_requirement")
        _validate_result(linked, documents, self.reader, read_previous_item_ids={"old_requirement"})

        for changes in ([], [linked.changes[0].model_copy(update={"afterEvidence": []})]):
            with self.subTest(changes=changes):
                result = linked.model_copy(update={"changes": changes})
                with self.assertRaisesRegex(ValueError, "수정에는 이전·최신 공고 근거"):
                    _validate_result(result, documents, self.reader, read_previous_item_ids={"old_requirement"})

    def test_only_the_same_carried_item_can_reuse_its_exact_older_notice_evidence(self):
        prior = self._prior_checklist()
        earlier = self.before.model_copy(update={"noticeVersionId": "older_notice"})
        prior.items[0].evidence = [earlier]
        documents = self.documents.model_copy(update={"previousChecklist": prior})
        carried = self.item.model_copy(update={"previousItemId": "old_requirement", "criteria": "접근성 점검",
                                               "evidence": [earlier, self.after]})
        result = self.result.model_copy(update={"changes": [], "checklistItems": [carried]})
        _validate_result(result, documents, self.reader, read_previous_item_ids={"old_requirement"})

        changed = earlier.model_copy(update={"excerpt": "같은 오래된 공고에 있었다고 주장하는 다른 인용"})
        altered = carried.model_copy(update={"evidence": [changed, self.after]})
        added = carried.model_copy(update={"position": 2, "previousItemId": None})
        for items in ([altered], [carried, added]):
            with self.subTest(items=items):
                with self.assertRaisesRegex(ValueError, "원문과 일치하지 않는 근거"):
                    _validate_result(result.model_copy(update={"checklistItems": items}), documents, self.reader,
                                     read_previous_item_ids={"old_requirement"})

    def test_changed_item_can_cite_only_stored_historical_before_evidence(self):
        prior = self._prior_checklist()
        earlier = self.before.model_copy(update={"noticeVersionId": "older_notice"})
        unrelated = earlier.model_copy(update={"excerpt": "다른 항목에만 저장된 근거"})
        other = prior.items[0].model_copy(update={"id": "other_requirement", "position": 2, "evidence": [unrelated]})
        prior.items[0].evidence = [earlier, self.after]
        prior.items.append(other)
        documents = self.documents.model_copy(update={"previousChecklist": prior})
        read_ids = {"old_requirement", "other_requirement"}
        linked = self._result_linked_to("old_requirement")
        linked.checklistItems.append(ChecklistItem.model_validate({
            **other.model_dump(exclude={"id"}), "previousItemId": other.id,
        }))
        change = linked.changes[0].model_copy(update={"beforeEvidence": [earlier]})
        _validate_result(linked.model_copy(update={"changes": [change]}), documents, self.reader,
                         read_previous_item_ids=read_ids)

        forged = earlier.model_copy(update={"excerpt": "저장된 적 없는 근거"})
        for invalid_ref in (unrelated, self.after, forged):
            with self.subTest(ref=invalid_ref):
                invalid = change.model_copy(update={"beforeEvidence": [invalid_ref]})
                with self.assertRaisesRegex(ValueError, "변경 전 근거"):
                    _validate_result(linked.model_copy(update={"changes": [invalid]}), documents, self.reader,
                                     read_previous_item_ids=read_ids)

    def _withdrawal_case(self, notice_text, excerpt=None, next_block=None):
        prior = self._prior_checklist()
        prior.items[0].title = "공동수급협정서 제출"
        current_body = self.documents.current.documents[0]
        new_block = DocumentBlock(locator="5. 제출 서류 정정", text=notice_text)
        blocks = [*current_body.blocks, new_block]
        if next_block:
            blocks.append(DocumentBlock(locator="6. 정정 후 예외 조건", text=next_block))
        current_body = current_body.model_copy(update={"blocks": blocks})
        current = self.documents.current.model_copy(update={"documents": [current_body]})
        documents = self.documents.model_copy(update={"current": current, "previousChecklist": prior})
        reader = DocumentReader(AnalysisRequest(previous=documents.previous, current=current))
        reader.read_document("previous", documents.previous.documents[0].document_id)
        reader.read_document("current", current_body.document_id)
        after = self.after.model_copy(update={"location": new_block.locator, "excerpt": excerpt or notice_text})
        removed = RevisionChange(
            category="DOCUMENT", kind="REMOVED", summary="공동수급협정서 제출 의무 철회",
            beforeEvidence=[self.before], afterEvidence=[after], previousItemIds=["old_requirement"], newItemPositions=[],
        )
        return documents, reader, removed

    def test_removal_requires_explicit_current_notice_evidence_for_that_requirement(self):
        for notice_text, excerpt in (
            ("공동수급협정서 제출 의무를 폐지합니다.", None),
            ("공동수급협정서 | 제출 | 삭제", None),
            ("공동수급협정서는 제출하지 않아도 됩니다.", None),
        ):
            with self.subTest(notice=notice_text):
                documents, reader, removal = self._withdrawal_case(notice_text, excerpt)
                result = self.result.model_copy(update={"checklistItems": [], "changes": [removal]})
                _validate_result(result, documents, reader, read_previous_item_ids={"old_requirement"})

        for notice_text, excerpt in (
            ("제출 일정만 변경합니다.", None),
            ("공동수급협정서 제출 의무를 폐지하지 않습니다.", None),
            ("공동수급협정서 제출 양식을 삭제합니다.", None),
            ("작성 예시에서 공동수급협정서 제출 의무를 삭제합니다.", None),
            ("기술제안서 제출 의무를 폐지합니다. 공동수급협정서는 제출합니다.", None),
            ("단독 입찰인 경우 공동수급협정서 제출 의무를 면제합니다.", "공동수급협정서 제출 의무를 면제합니다."),
        ):
            with self.subTest(notice=notice_text):
                documents, reader, removal = self._withdrawal_case(notice_text, excerpt)
                result = self.result.model_copy(update={"checklistItems": [], "changes": [removal]})
                with self.assertRaisesRegex(ValueError, "철회를 뒷받침"):
                    _validate_result(result, documents, reader, read_previous_item_ids={"old_requirement"})

    def test_previous_requirement_cannot_be_removed_and_carried_at_the_same_time(self):
        documents, reader, removal = self._withdrawal_case("공동수급협정서 제출 의무를 폐지합니다.")
        carried = self.item.model_copy(update={"previousItemId": "old_requirement"})
        result = self.result.model_copy(update={"checklistItems": [carried], "changes": [removal]})
        with self.assertRaisesRegex(ValueError, "철회하면서 유지하거나 수정"):
            _validate_result(result, documents, reader, read_previous_item_ids={"old_requirement"})

    def test_withdrawal_does_not_drop_requirements_preserved_by_an_adjacent_exception(self):
        withdrawal = "공동수급협정서 제출 의무를 면제합니다."
        for exception in (
            "다만 공동수급으로 입찰하는 경우 협정서를 제출해야 합니다.",
            "※ 단, 공동수급으로 입찰하는 경우\n공동수급협정서를 제출하여야 합니다.",
        ):
            for separate_block in (False, True):
                with self.subTest(exception=exception, separate_block=separate_block):
                    documents, reader, removal = (
                        self._withdrawal_case(withdrawal, next_block=exception) if separate_block
                        else self._withdrawal_case(f"{withdrawal} {exception}", excerpt=withdrawal)
                    )
                    result = self.result.model_copy(update={"checklistItems": [], "changes": [removal]})
                    with self.assertRaisesRegex(ValueError, "철회를 뒷받침"):
                        _validate_result(result, documents, reader, read_previous_item_ids={"old_requirement"})

        documents, reader, removal = self._withdrawal_case(
            withdrawal, next_block="다만 기술제안서는 기존과 같이 제출해야 합니다.",
        )
        result = self.result.model_copy(update={"checklistItems": [], "changes": [removal]})
        _validate_result(result, documents, reader, read_previous_item_ids={"old_requirement"})

    def test_revision_reads_ready_previous_checklist_through_its_tool(self):
        checklist = self._prior_checklist()
        item = checklist.items[0]
        other_items = [item.model_copy(update={"id": f"old_{i}", "position": i}) for i in range(2, 12)]
        documents = self.documents.model_copy(update={
            "previousChecklist": checklist.model_copy(update={"items": [item, *other_items]}),
        })
        linked = self._result_linked_to("old_requirement")
        linked.checklistItems.extend(
            ChecklistItem.model_validate({**old.model_dump(exclude={"id"}), "previousItemId": old.id})
            for old in other_items
        )

        def make_agent(pages, **options):
            list_documents, read_document, read_previous_checklist = options["tools"]

            def invoke(_):
                for document in list_documents():
                    read_document(document["source"], document["document_id"])
                if pages:
                    previous = read_previous_checklist()
                    self.assertEqual(previous["noticeVersionId"], documents.fromVersionId)
                    self.assertEqual(previous["items"][0]["id"], "old_requirement")
                    self.assertEqual(previous["items"][0]["evidence"], [self.before.model_dump(mode="json")])
                    self.assertEqual(previous["next_item"], 11)
                    if pages == 2:
                        last = read_previous_checklist(previous["next_item"])
                        self.assertEqual([item["id"] for item in last["items"]], ["old_11"])
                        self.assertIsNone(last["next_item"])
                return {"structured_response": linked if pages else self.result}

            return SimpleNamespace(invoke=invoke)

        for pages in (0, 1, 2):
            with (
                self.subTest(pages=pages),
                patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}),
                patch("deepagents.create_deep_agent", side_effect=lambda **opts: make_agent(pages, **opts)),
                patch("deepagents.register_harness_profile"),
                patch("langchain_openai.ChatOpenAI"),
            ):
                if pages == 2:
                    self.assertEqual(analyze_revision_documents(documents), linked)
                else:
                    with self.assertRaisesRegex(ValueError, "이전 체크리스트.*끝까지"):
                        analyze_revision_documents(documents)
