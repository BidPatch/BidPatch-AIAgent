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
from agent.evidence import RevisionDraft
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

    def _check_quotes(self, source, change_quote, item_quote, *, extra_item_quotes=()):
        self.documents.current.documents[0].blocks[1].text = source
        refs = [self.after.model_copy(update={"excerpt": q}) for q in (item_quote, *extra_item_quotes)]
        item = self.item.model_copy(update={"evidence": refs})
        after = self.after.model_copy(update={"excerpt": change_quote})
        change = self.change.model_copy(update={"afterEvidence": [after]})
        result = self.result.model_copy(update={"changes": [change], "checklistItems": [item]})
        _validate_result(result, self.documents, self._read_both(self.documents))

    def test_partially_overlapping_quotes_resolve_in_the_same_original_passage(self):
        source = "모든 사용자 화면을 KWCAG\n 2.2에 맞게 개발하고 결과를 점검해야 합니다."
        left = "모든 사용자 화면을 KWCAG 2.2에 맞게 개발하고"
        right = "KWCAG 2.2에 맞게 개발하고 결과를 점검해야 합니다."
        self._check_quotes(source, left, right)
        self._check_quotes(source, right, left)
        self._check_quotes("개발 범위 | 웹 접근성 적용 | 필수", "개발 범위 | 웹 접근성 적용", "웹 접근성 적용 | 필수")

    def test_complete_version_can_be_the_shared_span(self):
        self._check_quotes("KWCAG 2.2 개발 완료.", "KWCAG 2.2", "2.2 개발 완료.")
        self._check_quotes("기존 2.21, 최신 2.2", "최신 2.2", "2.2")
        self._check_quotes("제출 3부 이상", "제출 3", "3부 이상")

    def test_incomplete_number_cannot_link_the_item_to_the_new_notice(self):
        with self.assertRaisesRegex(ValueError, "원문과 일치하지 않는"):
            self._check_quotes("증빙 12부 제출", "증빙 12부 제출", "2부 제출")

    def test_disjoint_or_trivial_overlap_does_not_link_requirements(self):
        for text, left, right in (
            ("웹 접근성 기준 적용. 인증심사 기준 적용.", "웹 접근성 기준 적용.", "인증심사 기준 적용."),
            ("접근성 점검 | 기술 협조", "접근성 점검 |", "| 기술 협조"),
            ("접근성 점검 및 시정", "접근성 점검 및", "및 시정"),
            ("기능 A 적용. 기능 B 보완.", "기능 A 적용.", ". 기능 B 보완."),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "공통된 최신 원문 근거"):
                self._check_quotes(text, left, right)

    def test_repeated_excerpt_needs_context_but_one_unambiguous_pair_is_enough(self):
        source = "모바일 웹 접근성 점검 실시. PC 웹 접근성 점검 실시."
        for item in ("웹 접근성 점검", "모바일 웹 접근성 점검"):
            with self.subTest(item=item), self.assertRaisesRegex(ValueError, "앞뒤 문맥"):
                self._check_quotes(source, "웹 접근성 점검", item)
        self._check_quotes(source, "모바일 웹 접근성 점검", "웹 접근성 점검",
                           extra_item_quotes=["모바일 웹 접근성 점검 실시."])

    def test_identical_text_from_a_different_attachment_cannot_supply_the_link(self):
        body = self.documents.current.documents[0]
        self.documents.current.documents.append(body.model_copy(update={"document_id": "annex"}))
        self.documents.attachments["annex"] = "att_2"
        ref = self.after.model_copy(update={"attachmentId": "att_2"})
        item = self.item.model_copy(update={"evidence": [ref]})
        with self.assertRaisesRegex(ValueError, "공통된 최신 원문 근거"):
            _validate_result(self.result.model_copy(update={"checklistItems": [item]}),
                             self.documents, self._read_both(self.documents))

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

    def test_revision_title_limit_matches_spring_utf16_length(self):
        self.item.title = " \u3000" + "가" * 498 + "📄\u2002 "
        _validate_result(self.result, self.documents, self.reader)
        for suffix in ("가", "\u00a0", "\u0085", "\u2007", "\u202f"):
            self.item.title = "가" * 498 + "📄" + suffix
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "제목.*500"):
                _validate_result(self.result, self.documents, self.reader)

    def _unchanged_technical_clause(self):
        # Isolate unrelated validations from the fixture's new accessibility requirement.
        self.documents.current.documents[0].blocks[1].text = self.before.excerpt
        self.after = self.after.model_copy(update={"excerpt": self.before.excerpt})
        self.item = self.item.model_copy(update={"evidence": [self.after]})
        self.reader = self._read_both(self.documents)

    @staticmethod
    def _read_both(documents):
        reader = DocumentReader(AnalysisRequest(previous=documents.previous, current=documents.current))
        for source, doc_id in reader.documents:
            reader.read_document(source, doc_id)
        return reader

    def test_empty_result_requires_reading_all_attachments(self):
        self._unchanged_technical_clause()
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

    def test_declared_requirement_needs_current_checklist_link_and_evidence(self):
        for kind in ("ADDED", "UPDATED"):
            change = self.change.model_copy(update={"kind": kind, "newItemPositions": []})
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "체크리스트 항목이 누락"):
                _validate_result(self.result.model_copy(update={"changes": [change], "checklistItems": []}),
                                 self.documents, self.reader)
        old = self.item.model_copy(update={"evidence": [self.before]})
        with self.assertRaisesRegex(ValueError, "최신 원문 근거"):
            _validate_result(self.result.model_copy(update={"checklistItems": [old]}), self.documents, self.reader)

    def test_previous_and_current_evidence_and_identifier_rules_still_apply(self):
        missing_before = self.change.model_copy(update={"beforeEvidence": []})
        with self.assertRaisesRegex(ValueError, "변경 전 원문 근거"):
            _validate_result(self.result.model_copy(update={"changes": [missing_before]}), self.documents, self.reader)
        documents = self.documents.model_copy(update={"previousChecklist": self._prior_checklist()})
        previous = documents.previousChecklist.items[0]
        carried = ChecklistItem(**previous.model_dump(exclude={"id", "previousItemId"}), previousItemId=previous.id)
        added = self.change.model_copy(update={"kind": "ADDED", "previousItemIds": [previous.id],
                                               "beforeEvidence": [], "newItemPositions": [2]})
        items = [carried, self.item.model_copy(update={"position": 2})]
        with self.assertRaisesRegex(ValueError, "신규 요건"):
            _validate_result(self.result.model_copy(update={"changes": [added], "checklistItems": items}),
                             documents, self.reader, read_previous_item_ids={previous.id})

    def test_explicit_different_version_in_checklist_conflicts_with_quoted_table_row(self):
        old, new = "접근성 기준 | KWCAG 2.1", "접근성 기준 | (KWCAG) 2.2"
        self.documents.previous.documents[0].blocks[1].text = old
        self.documents.current.documents[0].blocks[1].text = new
        reader = self._read_both(self.documents)
        before = self.before.model_copy(update={"excerpt": old})
        after = self.after.model_copy(update={"excerpt": new})
        change = self.change.model_copy(update={"beforeEvidence": [before], "afterEvidence": [after]})
        stale = self.item.model_copy(update={"title": "평가 기준", "criteria": old, "evidence": [after]})
        with self.assertRaisesRegex(ValueError, "규격 버전"):
            _validate_result(self.result.model_copy(update={"changes": [change], "checklistItems": [stale]}),
                             self.documents, reader)
        updated = stale.model_copy(update={"criteria": new})
        _validate_result(self.result.model_copy(update={"changes": [change], "checklistItems": [updated]}),
                         self.documents, reader)

    def test_new_condition_in_same_block_needs_distinct_coverage(self):
        text = "인증심사 미준수 항목은 하자보수 기간 내 무상으로 시정해야 한다."
        self.documents.current.documents[0].blocks[1].text += " " + text
        reader = self._read_both(self.documents)
        evidence = self.after.model_copy(update={"excerpt": text})
        item = self.item.model_copy(update={
            "title": "하자보수", "criteria": "하자보수 기간 내 추가 대가 없이 보완", "position": 2, "evidence": [evidence]})
        added = self.change.model_copy(update={
            "kind": "ADDED", "summary": "무상 시정 의무", "beforeEvidence": [],
            "afterEvidence": [evidence], "newItemPositions": [2]})
        complete = self.result.model_copy(update={
            "changes": [self.change, added], "checklistItems": [self.item, item]})
        _validate_result(complete, self.documents, reader)
        for malformed in (
            {"afterEvidence": [], "beforeEvidence": [self.before]},
            {"newItemPositions": [1]},
            {"newItemPositions": []},
        ):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                _validate_result(complete.model_copy(update={
                    "changes": [self.change, added.model_copy(update=malformed)]}), self.documents, reader)

    def test_added_and_removed_need_current_evidence_even_without_previous_checklist(self):
        self._unchanged_technical_clause()
        for kind in ("ADDED", "REMOVED"):
            change = self.change.model_copy(update={"kind": kind, "afterEvidence": [], "newItemPositions": []})
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                _validate_result(self.result.model_copy(update={"changes": [change], "checklistItems": []}),
                                 self.documents, self.reader)

    def test_format_change_or_reordering_does_not_create_a_new_obligation(self):
        self.documents.current.documents[0].blocks.reverse()
        self.documents.current.documents[0].blocks[0].text = " ○ 사용자  화면의 웹 접근성을 점검해야 합니다 "
        _validate_result(self.result.model_copy(update={"changes": [], "checklistItems": []}),
                         self.documents, self._read_both(self.documents))

    def test_requirement_accepts_same_table_row_with_a_shorter_quote(self):
        self._unchanged_technical_clause()
        text = "하자보수 | 하자보수 기간 내 무상 시정"
        self.documents.current.documents.append(Document(
            document_id="attachment", name="과업지시서",
            blocks=[DocumentBlock(locator="표 1 행 2", text=text)],
        ))
        self.documents.attachments["attachment"] = "att_1"
        reader = self._read_both(self.documents)
        ref = self.after.model_copy(update={"attachmentId": "att_1", "location": "표 1 행 2", "excerpt": text})
        change = self.change.model_copy(update={"kind": "ADDED", "summary": "시정 조건 추가",
                                                "beforeEvidence": [], "afterEvidence": [ref]})
        item = self.item.model_copy(update={
            "title": "하자보수", "criteria": "기간 내 별도 대금 청구 없이 보완",
            "evidence": [ref.model_copy(update={"excerpt": "하자보수 기간 내 무상 시정"})],
        })
        valid = self.result.model_copy(update={"changes": [change], "checklistItems": [item]})
        _validate_result(valid, self.documents, reader)
        with self.assertRaisesRegex(ValueError, "최신 원문 근거"):
            _validate_result(valid.model_copy(update={"checklistItems": [self.item]}), self.documents, reader)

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

    def test_document_update_requires_new_item_evidence_even_if_change_already_cites_it(self):
        original, current = "제안서 1부 제출", "제안서 3부 제출"
        self.documents.previous.documents[0].blocks[1].text = original
        self.documents.current.documents[0].blocks[1].text = current
        self.before.excerpt = original
        self.after.excerpt = current
        self.item.title = "제안서 제출"
        self.item.criteria = current
        prior = self._prior_checklist()
        prior.items[0].criteria = original
        self.documents.previousChecklist = prior
        reader = self._read_both(self.documents)
        linked = self._result_linked_to(prior.items[0].id)
        read = {prior.items[0].id}
        for category in ("DOCUMENT", "ELIGIBILITY", "RESUBMISSION", "GENERAL"):
            with self.subTest(category=category):
                linked.changes[0].category = category
                linked.checklistItems[0].evidence = [self.before]
                with self.assertRaisesRegex(ValueError, "최신 원문 근거"):
                    _validate_result(linked, self.documents, reader, read_previous_item_ids=read)
                linked.checklistItems[0].evidence = [self.after]
                _validate_result(linked, self.documents, reader, read_previous_item_ids=read)

    def test_general_info_without_an_item_preserves_unchanged_previous_item(self):
        prior = self._prior_checklist()
        self.documents.previousChecklist = prior
        old = prior.items[0]
        carried = ChecklistItem(**old.model_dump(exclude={"id", "previousItemId"}), previousItemId=old.id)
        general = self.change.model_copy(update={"category": "GENERAL", "newItemPositions": []})
        result = self.result.model_copy(update={"changes": [general], "checklistItems": [carried]})
        _validate_result(result, self.documents, self.reader, read_previous_item_ids={old.id})

    def test_new_item_cannot_reuse_only_previous_notice_evidence_by_omitting_its_position(self):
        self.documents.previousChecklist = self._prior_checklist()
        old = self.documents.previousChecklist.items[0]
        carried = ChecklistItem(**old.model_dump(exclude={"id", "previousItemId"}), previousItemId=old.id)
        new = self.item.model_copy(update={"position": 2, "evidence": [self.before]})
        added = self.change.model_copy(update={
            "category": "DOCUMENT", "kind": "ADDED", "beforeEvidence": [], "newItemPositions": [],
        })
        result = self.result.model_copy(update={"changes": [added], "checklistItems": [carried, new]})
        with self.assertRaisesRegex(ValueError, "최신 원문 근거"):
            _validate_result(result, self.documents, self.reader, read_previous_item_ids={old.id})
        new.evidence = [self.after]
        with self.assertRaisesRegex(ValueError, "2번.*추가 또는 수정"):
            _validate_result(result, self.documents, self.reader, read_previous_item_ids={old.id})
        added.newItemPositions = [new.position]
        _validate_result(result, self.documents, self.reader, read_previous_item_ids={old.id})

    def test_empty_ready_checklist_still_requires_a_change_for_a_new_item(self):
        prior = self._prior_checklist()
        prior.items = []
        self.documents.previousChecklist = prior
        result = self.result.model_copy(update={"changes": []})
        with self.assertRaisesRegex(ValueError, "1번.*추가 또는 수정"):
            _validate_result(result, self.documents, self.reader)
        prior.status = "QUEUED"
        _validate_result(result, self.documents, self.reader)

    def test_old_quote_cannot_mask_a_stale_version_or_bypass_source_checks(self):
        self.documents.previous.documents[0].blocks[1].text = "KWCAG 2.1 적용"
        reader = self._read_both(self.documents)
        self.before.excerpt = "KWCAG 2.1 적용"
        self.item.criteria = "KWCAG 2.1 적용"
        self.item.evidence = [self.before, self.after]
        with self.assertRaisesRegex(ValueError, "규격 버전"):
            _validate_result(self.result, self.documents, reader)
        self.item.criteria = "KWCAG 2.2 적용"
        self.item.evidence[0] = self.before.model_copy(update={"excerpt": "인용되지 않은 문장"})
        with self.assertRaisesRegex(ValueError, "원문과 일치하지 않는 근거"):
            _validate_result(self.result, self.documents, reader)

    def test_linked_updated_item_must_match_the_current_version_even_when_it_cites_both(self):
        self.before.excerpt = "KWCAG 2.1 적용"
        self.documents.previous.documents[0].blocks[1].text = self.before.excerpt
        self.documents.previousChecklist = self._prior_checklist()
        reader = self._read_both(self.documents)
        linked = self._result_linked_to("old_requirement")
        item, = linked.checklistItems
        item.evidence = [self.before, self.after]
        item.criteria = "KWCAG 2.1 적용"
        with self.assertRaisesRegex(ValueError, "규격 버전"):
            _validate_result(linked, self.documents, reader, read_previous_item_ids={"old_requirement"})
        item.criteria = "KWCAG 2.2 적용"
        validated = _validate_result(linked, self.documents, reader, read_previous_item_ids={"old_requirement"})
        self.assertEqual(validated.checklistItems[0].evidence, [self.before, self.after])

    def test_partial_revision_keeps_the_old_sentence_supporting_unchanged_terms(self):
        self.before.excerpt = "KWCAG 2.2를 준수하고 하자보수는 1년 무상으로 한다."
        self.after.excerpt = "하자보수 기간만 2년으로 연장한다."
        self.documents.previous.documents[0].blocks[1].text = self.before.excerpt
        self.documents.current.documents[0].blocks[1].text = self.after.excerpt
        self.change.summary = "하자보수 기간을 1년에서 2년으로 연장"
        self.item.criteria = "KWCAG 2.2 준수 및 2년 무상 하자보수"
        self.item.evidence = [self.before, self.after]
        expected = self.result.model_dump()
        validated = _validate_result(self.result, self.documents, self._read_both(self.documents))
        self.assertEqual(validated.model_dump(), expected)

    def test_history_is_not_automatically_copied_into_current_items(self):
        validated = _validate_result(self.result, self.documents, self.reader)
        self.assertEqual(validated.checklistItems[0].evidence, [self.after])
        self.assertEqual(validated.changes[0].beforeEvidence, [self.before])

    def test_mixed_evidence_remains_intact_across_multiple_changes(self):
        retained = self.before.model_copy(update={"excerpt": "점검 비용은 수행사가 부담합니다."})
        self.documents.previous.documents[0].blocks[1].text += " " + retained.excerpt
        self.item.evidence = [self.before, retained, self.after]
        self.result.checklistItems.append(self.item.model_copy(update={"position": 2}))
        self.result.changes.append(self.change.model_copy(update={
            "newItemPositions": [2], "beforeEvidence": [retained],
        }))
        validated = _validate_result(self.result, self.documents, self._read_both(self.documents))
        for item in validated.checklistItems:
            self.assertEqual(item.evidence, [self.before, retained, self.after])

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
        self._unchanged_technical_clause()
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
        second_item = self.item.model_copy(update={
            "position": 2, "title": "접근성 점검 결과 기록", "evidence": [self.after, self.before],
        })
        result = self.result.model_copy(update={"changes": [split], "checklistItems": [self.item, second_item]})
        validated = _validate_result(result, documents, self.reader, read_previous_item_ids={"old_requirement"})
        self.assertEqual(validated.checklistItems[1].evidence, [self.after, self.before])
        self.assertEqual(validated.changes[0].beforeEvidence, [self.before])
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
        self._unchanged_technical_clause()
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

    def _withdrawal_case(self, notice_text):
        prior = self._prior_checklist()
        previous = self.documents.previous.model_copy(deep=True)
        old = DocumentBlock(locator="5. 제출 서류", text="공동수급협정서를 제출해야 합니다.")
        previous.documents[0].blocks.append(old)
        before = self.before.model_copy(update={"location": old.locator, "excerpt": old.text})
        prior.items[0].title = "공동수급협정서 제출"
        prior.items[0].criteria = old.text
        prior.items[0].evidence = [before]
        current_body = self.documents.current.documents[0]
        new_block = DocumentBlock(locator="5. 제출 서류 정정", text=notice_text)
        blocks = [*current_body.blocks, new_block]
        current_body = current_body.model_copy(update={"blocks": blocks})
        current = self.documents.current.model_copy(update={"documents": [current_body]})
        documents = self.documents.model_copy(update={"previous": previous, "current": current, "previousChecklist": prior})
        reader = self._read_both(documents)
        after = self.after.model_copy(update={"location": new_block.locator, "excerpt": notice_text})
        removed = RevisionChange(
            category="DOCUMENT", kind="REMOVED", summary="공동수급협정서 제출 의무 철회",
            beforeEvidence=[before], afterEvidence=[after], previousItemIds=["old_requirement"], newItemPositions=[],
        )
        return documents, reader, removed

    def test_removal_accepts_varied_wording_only_with_a_verified_current_citation(self):
        for text in (
            "공동수급협정서 제출 의무를 폐지합니다.",
            "공동수급협정서 | 제출 | 삭제",
            "향후 참여 업체는 공동수급협정서를 별도로 낼 필요가 없습니다.",
        ):
            with self.subTest(text=text):
                documents, reader, removal = self._withdrawal_case(text)
                result = self.result.model_copy(update={"checklistItems": [], "changes": [removal]})
                _validate_result(result, documents, reader, read_previous_item_ids={"old_requirement"})
                forged = removal.afterEvidence[0].model_copy(update={"excerpt": "공동수급협정서 면제"})
                for evidence in ([], [self.before], [forged]):
                    invalid = removal.model_copy(update={"afterEvidence": evidence})
                    with self.assertRaises(ValueError):
                        _validate_result(result.model_copy(update={"changes": [invalid]}), documents, reader,
                                         read_previous_item_ids={"old_requirement"})

    def test_previous_requirement_cannot_be_removed_and_carried_at_the_same_time(self):
        documents, reader, removal = self._withdrawal_case("공동수급협정서 제출 의무를 폐지합니다.")
        carried = self.item.model_copy(update={"previousItemId": "old_requirement"})
        result = self.result.model_copy(update={"checklistItems": [carried], "changes": [removal]})
        with self.assertRaisesRegex(ValueError, "철회하면서 유지하거나 수정"):
            _validate_result(result, documents, reader, read_previous_item_ids={"old_requirement"})

    def test_removal_cannot_point_to_a_new_item_or_remove_the_same_id_twice(self):
        documents, reader, removal = self._withdrawal_case("공동수급협정서 제출 의무를 폐지합니다.")
        linked = removal.model_copy(update={"newItemPositions": [1]})
        for changes in ([linked], [removal, removal]):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "철회"):
                _validate_result(self.result.model_copy(update={"changes": changes}), documents, reader,
                                 read_previous_item_ids={"old_requirement"})

    def test_revision_reads_ready_previous_checklist_through_its_tool(self):
        checklist = self._prior_checklist()
        item = checklist.items[0]
        other_items = [item.model_copy(update={"id": f"old_{i}", "position": i}) for i in range(2, 12)]
        # The last carried requirement cites a version older than either source read in this run.
        other_items[-1].evidence = [self.before.model_copy(update={"noticeVersionId": "older_notice"})]
        documents = self.documents.model_copy(update={
            "previousChecklist": checklist.model_copy(update={"items": [item, *other_items]}),
        })
        linked = self._result_linked_to("old_requirement")
        linked.checklistItems.extend(
            ChecklistItem.model_validate({**old.model_dump(exclude={"id"}), "previousItemId": old.id})
            for old in other_items
        )

        def make_agent(pages, **options):
            self.assertIs(options["response_format"], RevisionDraft)
            self.assertIn("확정할 수 없으면 dueAt은 null", options["system_prompt"])
            self.assertIn("내용 요건에 마감 확인 메모를 덧붙이거나", options["system_prompt"])
            self.assertNotIn("NEEDS_CONFIRMATION", options["system_prompt"])
            list_documents, read_document, read_previous_checklist = options["tools"]

            def invoke(_):
                refs = {}
                for document in list_documents():
                    block = read_document(document["source"], document["document_id"])["blocks"][1]
                    refs[document["source"]] = {"blockId": block["blockId"], "excerpt": block["text"]}
                self.assertNotEqual(refs["previous"]["blockId"], refs["current"]["blockId"])
                stored = {}
                if pages:
                    previous = read_previous_checklist()
                    self.assertEqual(previous["noticeVersionId"], documents.fromVersionId)
                    self.assertEqual(previous["items"][0]["id"], "old_requirement")
                    ref, = previous["items"][0]["evidence"]
                    self.assertTrue(ref["blockId"])
                    self.assertEqual(ref, {**self.before.model_dump(mode="json"), "blockId": ref["blockId"]})
                    self.assertEqual(previous["next_item"], 11)
                    rows = list(previous["items"])
                    if pages == 2:
                        last = read_previous_checklist(previous["next_item"])
                        self.assertEqual([item["id"] for item in last["items"]], ["old_11"])
                        self.assertIsNone(last["next_item"])
                        rows.extend(last["items"])
                    for row in rows:
                        ref, = row["evidence"]
                        stored[row["id"]] = {"blockId": ref["blockId"], "excerpt": ref["excerpt"]}
                draft = (linked if pages else self.result).model_dump(mode="json")
                draft["changes"][0]["beforeEvidence"] = [refs["previous"]]
                draft["changes"][0]["afterEvidence"] = [refs["current"]]
                draft["checklistItems"][0]["evidence"] = [refs["current"]]
                for carried in draft["checklistItems"][1:]:
                    carried["evidence"] = [stored.get(carried["previousItemId"], refs["previous"])]
                return {"structured_response": draft}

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
