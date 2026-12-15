"""Regression tests with real uploaded DOCX fixtures and fixed model answers."""

import unittest

from docx import Document
from docx.oxml import OxmlElement

import test_document_review as review
from agent.contracts import DocumentReviewResult
from agent.review import ReviewReader, _validate_result
from agent.review_loader import ReviewSource, load_pinned_review


class ReviewIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.case = review.DocumentReviewTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.path = self.case.documents / "proof-1.docx"

    def test_cannot_clip_a_number_to_prove_compliance(self):
        self.case.checklist["items"][0].update(title="웹 접근성", criteria="KWCAG 2.2 적용")
        for original, cut in (("KWCAG 2.21", "KWCAG 2.2"), ("증빙 12부 제출", "2부 제출")):
            doc = Document()
            doc.add_paragraph(original)
            doc.save(self.path)
            with self.subTest(cut=cut), self.assertRaisesRegex(ValueError, "원문"):
                self.case._validate_finding("SATISFIED", excerpt=cut)

    def test_incomplete_evidence_is_scoped_to_the_cited_block(self):
        doc = Document()
        p = doc.add_paragraph("실적 1")
        formula = OxmlElement("m:oMath")
        formula.append(OxmlElement("m:f"))
        p._p.append(formula)
        p.add_run("2건")
        doc.add_paragraph("실적 증명서 별도 첨부")
        doc.save(self.path)
        inputs = load_pinned_review(ReviewSource.model_validate(self.case.reviews[0]), self.case.documents)
        reader = ReviewReader(inputs)
        item, = reader.list_checklist_items()
        file, = reader.list_documents()
        self.assertTrue(file.get("partial"))
        blocks = reader.read_document(file["document_id"])["blocks"]
        self.assertNotIn("실적 12건", [block["text"] for block in blocks])

        def validate(block, status):
            evidence = {"documentId": file["document_id"], "location": block["locator"], "excerpt": block["text"]}
            output = DocumentReviewResult.model_validate({
                "reviewId": "rev_1", "items": [{
                    "checklistItemId": item["id"], "status": status, "reason": "고정 응답",
                    "nextAction": "확인", "noticeEvidence": [], "documentEvidence": [evidence],
                }],
            })
            return _validate_result(output, inputs, reader).items[0]

        for status in ("SATISFIED", "NEEDS_UPDATE"):
            with self.subTest(status=status):
                ambiguous = validate(blocks[0], status)
                self.assertEqual(ambiguous.status, "NEEDS_CONFIRMATION")
                self.assertIn(self.path.name, ambiguous.nextAction)
                self.assertEqual(validate(blocks[-1], status).status, status)
        self.assertEqual(validate(blocks[-1], "MISSING").status, "NEEDS_CONFIRMATION")
