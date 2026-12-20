import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent.analysis import Document, DocumentBlock, DocumentReader, Snapshot
from agent.contracts import ChecklistItem, InitialChecklistResult, NoticeEvidence
from agent.evidence import EmptyReason, InitialDraft
from agent.initial_checklist import _validate_result, analyze_initial_checklist
from agent.notice_loader import InitialChecklistDocuments
from agent.notice_result_validation import require_intact_evidence
from agent.validation import ValidationIssue


VERSION_ID = "nv_initial"
ATTACHMENT_ID = "rfp"
PRICE_REQUIREMENT = "가격입찰서는 나라장터 전자입찰로 제출합니다."
JOINT_REQUIREMENT = "공동수급으로 참여할 경우 공동수급협정서를 제출해야 합니다."


class InitialChecklistTests(unittest.TestCase):
    def setUp(self):
        blocks = [DocumentBlock(locator=f"{page}쪽", text=f"입찰공고 안내 {page}") for page in range(1, 31)]
        blocks.append(DocumentBlock(locator="31쪽", text=PRICE_REQUIREMENT))
        self.documents = InitialChecklistDocuments(
            noticeVersionId=VERSION_ID,
            current=Snapshot(
                notice_number="DEMO-BID-001",
                revision="000",
                documents=[
                    Document(document_id="notice", name="입찰공고.pdf", blocks=blocks),
                    Document(
                        document_id=ATTACHMENT_ID,
                        name="제안요청서.docx",
                        blocks=[DocumentBlock(locator="본문 문단 1", text=JOINT_REQUIREMENT)],
                    ),
                ],
            ),
            attachments={"notice": None, ATTACHMENT_ID: ATTACHMENT_ID},
        )

    def run_analysis(
        self,
        *,
        skip_last_page=False,
        skip_attachment=False,
        attachment_excerpt=JOINT_REQUIREMENT,
        result_version_id=VERSION_ID,
        previous_item_id=None,
        item_title="공동수급협정서 제출",
        required_document="공동수급협정서",
        unit_label="가격입찰서",
    ):
        def make_agent(**options):
            self.assertIs(options["response_format"], InitialDraft)
            self.assertIn("확정할 수 없으면 dueAt은 null", options["system_prompt"])
            self.assertIn("내용 요건에 마감 확인 메모를 덧붙이거나", options["system_prompt"])
            self.assertNotIn("NEEDS_CONFIRMATION", options["system_prompt"])
            list_documents, read_document = options["tools"]

            def invoke(state):
                self.assertIn(VERSION_ID, state["messages"][0]["content"])
                self.assertNotIn("duplicateAttachmentIds", state["messages"][0]["content"])
                documents = list_documents()
                self.assertEqual([doc["source"] for doc in documents], ["current", "current"])
                body, attachment = documents
                self.assertEqual(attachment["document_id"], ATTACHMENT_ID)
                page = read_document(body["source"], body["document_id"])
                while page["next_block"] and not skip_last_page:
                    page = read_document(body["source"], body["document_id"], page["next_block"])
                if skip_last_page:
                    self.assertIsNotNone(page["next_block"])
                else:
                    self.assertEqual(page["blocks"][-1]["text"], PRICE_REQUIREMENT)
                attachment_page = None if skip_attachment else read_document(
                    attachment["source"], attachment["document_id"]
                )
                if skip_last_page or attachment_page is None:
                    return {"structured_response": {
                        "noticeVersionId": result_version_id, "checklistItems": [], "submissionUnits": [],
                    }}
                price_ref = {"blockId": page["blocks"][-1]["blockId"], "excerpt": PRICE_REQUIREMENT}
                joint_ref = {"blockId": attachment_page["blocks"][0]["blockId"], "excerpt": attachment_excerpt}
                self.assertNotEqual(price_ref["blockId"], joint_ref["blockId"])
                return {"structured_response": {
                    "noticeVersionId": result_version_id,
                    "checklistItems": [{
                        "title": item_title,
                        "applicability": "공동수급으로 참여하는 경우",
                        "requiredDocuments": [required_document],
                        "criteria": "공동수급 참여 시 협정서 제출",
                        "dueAt": None,
                        "submissionMethod": None,
                        "evidence": [joint_ref],
                        "position": 1,
                        "previousItemId": previous_item_id,
                    }],
                    "submissionUnits": [
                        {"unitCode": "PRICE_BID", "label": unit_label, "applicability": None,
                         "evidence": [price_ref]},
                        {"unitCode": "JOINT_AGREEMENT", "label": "공동수급협정서",
                         "applicability": "공동수급으로 참여하는 경우", "evidence": [joint_ref]},
                    ],
                }}

            return SimpleNamespace(invoke=invoke)

        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}),
            patch("deepagents.create_deep_agent", side_effect=make_agent),
            patch("deepagents.register_harness_profile"),
            patch("langchain_openai.ChatOpenAI"),
            patch("agent.evidence.request_repair", side_effect=ValueError("수정 불가")),
        ):
            return analyze_initial_checklist(self.documents)

    def test_returns_checklist_and_units_grounded_in_body_and_attachment(self):
        result = self.run_analysis()

        self.assertEqual(result.noticeVersionId, VERSION_ID)
        (item,) = result.checklistItems
        self.assertEqual(item.applicability, "공동수급으로 참여하는 경우")
        self.assertEqual(item.requiredDocuments, ["공동수급협정서"])
        self.assertIsNone(item.previousItemId)
        self.assertEqual(item.evidence[0].attachmentId, ATTACHMENT_ID)
        self.assertEqual(item.evidence[0].location, "본문 문단 1")
        self.assertEqual(item.evidence[0].excerpt, JOINT_REQUIREMENT)
        self.assertNotIn("blockId", result.model_dump_json())
        self.assertIsNone(result.submissionUnits[0].evidence[0].attachmentId)
        self.assertEqual(result.submissionUnits[0].evidence[0].location, "31쪽")

    def test_requires_all_document_pages(self):
        for size in (30, 200):
            with self.subTest(size=size), patch.dict(os.environ, {"BIDPATCH_PAGE_BLOCKS": str(size)}):
                body = self.documents.current.documents[0]
                body.blocks = [DocumentBlock(locator=f"{i}쪽", text="일반 안내") for i in range(1, size + 1)]
                body.blocks.append(DocumentBlock(locator=f"{size + 1}쪽", text=PRICE_REQUIREMENT))
                self.run_analysis()
                with self.assertRaisesRegex(ValueError, "끝까지 읽어야"):
                    self.run_analysis(skip_last_page=True)
        with self.assertRaisesRegex(ValueError, "끝까지 읽어야"):
            self.run_analysis(skip_attachment=True)

    def _read_all(self):
        reader = DocumentReader.for_current(self.documents.current)
        cursor = 1
        while cursor is not None:
            cursor = reader.read_document("current", "notice", cursor)["next_block"]
        reader.read_document("current", ATTACHMENT_ID)
        return reader

    def test_every_returned_item_and_unit_must_have_evidence(self):
        complete = self.run_analysis()
        reader = self._read_all()
        for field in ("checklistItems", "submissionUnits"):
            row = getattr(complete, field)[0].model_copy(update={"evidence": []})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "원문 근거"):
                _validate_result(complete.model_copy(update={field: [row]}), self.documents, reader)

    def test_intact_citation_must_cover_numbers_copied_from_a_broken_span(self):
        damaged = DocumentBlock(locator="1쪽", text="제안서 2부, 규격 2.2")
        damaged.mark_inline_gap()
        for text, expected in (("제안서", False), ("제안서 12부, 규격 2.2", False),
                               ("제안서 2부, 규격 2.21", False), ("규격 2.2에 맞춘 제안서 2부", True)):
            with self.subTest(text=text):
                blocks = [damaged, DocumentBlock(locator="2쪽", text=text)]
                details = {(VERSION_ID, None, block.locator): block for block in blocks}
                refs = [NoticeEvidence(noticeVersionId=VERSION_ID, attachmentId=None, location=block.locator,
                                       excerpt=block.text) for block in blocks]
                item = ChecklistItem(title="제안서", position=1, criteria=damaged.text, requiredDocuments=[],
                                     dueAt=None, submissionMethod=None, applicability=None, previousItemId=None,
                                     evidence=refs)
                if expected:
                    require_intact_evidence([item], details)
                else:
                    with self.assertRaises(ValidationIssue) as error:
                        require_intact_evidence([item], details)
                    self.assertEqual(error.exception.reason_code, "INLINE_GAP")

    def test_empty_list_allowed_for_no_requirements(self):
        body = self.documents.current.documents[0].blocks
        body[-1].text = "자료 제출 의무가 없습니다."
        self.documents.current.documents[1].blocks[0].text = "선택 자료는 제출할 수 있습니다."
        reader = self._read_all()
        result = InitialChecklistResult(noticeVersionId=VERSION_ID, checklistItems=[], submissionUnits=[])
        with self.assertRaisesRegex(ValueError, "판단 이유"):
            _validate_result(result, self.documents, reader)
        proof = EmptyReason(reason="선택 제출만 안내함", evidence=[
            {"blockId": "B1.31", "excerpt": body[-1].text},
        ])
        _validate_result(result, self.documents, reader, empty_reason=proof)
        proof.evidence[0].excerpt = "가짜 판단 근거"
        with self.assertRaisesRegex(ValueError, "일치하지 않습니다"):
            _validate_result(result, self.documents, reader, empty_reason=proof)

    def test_model_can_disregard_an_example_and_paraphrase_a_real_obligation(self):
        complete = self.run_analysis()
        blocks = self.documents.current.documents[0].blocks
        blocks[-1].text = "과거 입찰의 작성 예시입니다. 증명서를 제출해야 합니다."
        quote = "수행사는 하자보수 기간에 무상으로 시정해야 한다."
        self.documents.current.documents[1].blocks[0].text = quote
        reader = self._read_all()
        ref = complete.checklistItems[0].evidence[0].model_copy(update={"excerpt": quote})
        item = complete.checklistItems[0].model_copy(update={
            "title": "하자보수", "criteria": "수행사가 하자보수 기간에 추가 대가 없이 보완",
            "requiredDocuments": [], "applicability": None, "evidence": [ref],
        })
        result = complete.model_copy(update={"checklistItems": [item], "submissionUnits": []})
        _validate_result(result, self.documents, reader)

    def test_rejects_duplicate_submission_unit_codes(self):
        complete = self.run_analysis()
        reader = self._read_all()
        duplicate = complete.model_copy(update={"submissionUnits": [complete.submissionUnits[0]] * 2})
        with self.assertRaisesRegex(ValueError, "중복"):
            _validate_result(duplicate, self.documents, reader)

    def test_rejects_fabricated_quote_at_a_read_location(self):
        with self.assertRaises(ValueError):
            self.run_analysis(attachment_excerpt="공동수급협정서는 제출하지 않아도 됩니다.")

    def test_rejects_unrequested_version_or_previous_checklist_id(self):
        with self.assertRaisesRegex(ValueError, "공고 버전이 요청과"):
            self.run_analysis(result_version_id="another_version")
        with self.assertRaises(ValueError):
            self.run_analysis(previous_item_id="foreign_item")

    def test_rejects_empty_titles_and_document_names_even_with_real_evidence(self):
        for blank_field in ("item_title", "required_document", "unit_label"):
            with self.subTest(field=blank_field), self.assertRaisesRegex(ValueError, "이름"):
                self.run_analysis(**{blank_field: "  \t"})

    def test_rejects_title_over_spring_limit(self):
        for title in ("가" * 501, "\u00a0" + "가" * 500):
            with self.subTest(prefix=title[0]), self.assertRaisesRegex(ValueError, "제목.*500"):
                self.run_analysis(item_title=title)
