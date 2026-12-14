import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent.analysis import Document, DocumentBlock, Snapshot
from agent.contracts import InitialChecklistResult
from agent.initial_checklist import analyze_initial_checklist
from agent.notice_loader import InitialChecklistDocuments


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
        stop_after_first_page=False,
        skip_attachment=False,
        attachment_excerpt=JOINT_REQUIREMENT,
        result_version_id=VERSION_ID,
        previous_item_id=None,
        item_title="공동수급협정서 제출",
        required_document="공동수급협정서",
        unit_label="가격입찰서",
    ):
        def make_agent(**options):
            self.assertIs(options["response_format"], InitialChecklistResult)
            list_documents, read_document = options["tools"]

            def invoke(state):
                self.assertIn(VERSION_ID, state["messages"][0]["content"])
                self.assertIn(ATTACHMENT_ID, state["messages"][0]["content"])
                documents = list_documents()
                self.assertEqual([doc["source"] for doc in documents], ["current", "current"])
                body, attachment = documents
                page = read_document(body["source"], body["document_id"])
                self.assertEqual(page["next_block"], 31)
                if not stop_after_first_page:
                    page = read_document(body["source"], body["document_id"], page["next_block"])
                    self.assertEqual(page["blocks"][0]["text"], PRICE_REQUIREMENT)
                if not skip_attachment:
                    read_document(attachment["source"], attachment["document_id"])

                def reference(attachment_id, location, excerpt):
                    return {
                        "noticeVersionId": VERSION_ID,
                        "attachmentId": attachment_id,
                        "location": location,
                        "excerpt": excerpt,
                    }

                joint_ref = reference(ATTACHMENT_ID, "본문 문단 1", attachment_excerpt)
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
                         "evidence": [reference(None, "31쪽", PRICE_REQUIREMENT)]},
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
        self.assertIsNone(result.submissionUnits[0].evidence[0].attachmentId)
        self.assertEqual(result.submissionUnits[0].evidence[0].location, "31쪽")

    def test_requires_all_document_pages(self):
        for incomplete in ("stop_after_first_page", "skip_attachment"):
            with self.subTest(incomplete=incomplete), self.assertRaisesRegex(ValueError, "끝까지 읽어야"):
                self.run_analysis(**{incomplete: True})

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
