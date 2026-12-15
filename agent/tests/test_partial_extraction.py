import base64
import unittest
from io import BytesIO

from docx import Document
from docx.shared import Inches
from agent.document_parser import parse_document
from agent.review_loader import ReviewSource, load_pinned_review
import test_document_review as review


class ExtractionTests(unittest.TestCase):
    def test_same_upload_cannot_count_twice_even_if_renamed(self):
        case = review.DocumentReviewTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        first = case.reviews[0]["documents"][0]
        first["file_name"] = "실적증빙"
        case.reviews[0]["documents"].append({**first, "id": "duplicate"})
        (case.documents / "copy.docx").write_bytes((case.documents / "proof-1.docx").read_bytes())
        case.reviews[0]["documents"].append({**first, "id": "copy", "storage_key": "copy.docx"})
        inputs = load_pinned_review(ReviewSource.model_validate(case.reviews[0]), case.documents)
        self.assertEqual([doc.document_id for doc in inputs.documents], [first["id"]])
        self.assertEqual(inputs.documents[0].blocks[0].text, "유사 사업 수행 실적 1건")

    def test_docx_header_and_footer_table_belong_to_their_section(self):
        doc = Document()
        doc.add_paragraph("표지")
        section = doc.sections[0]
        section.header.paragraphs[0].text = "유사 사업 수행 실적 2건"
        section.footer.add_table(1, 1, Inches(2)).cell(0, 0).text = "증명서 123호"
        # The second section inherits the same header and footer.
        doc.add_section()
        buf = BytesIO()
        doc.save(buf)
        blocks = parse_document(buf.getvalue(), "실적.docx")
        self.assertEqual([(b.locator, b.text) for b in blocks], [
            ("본문 문단 1", "표지"), ("1구역 머리글 문단 1", "유사 사업 수행 실적 2건"),
            ("1구역 바닥글 표 1 1행", "증명서 123호"),
        ])
        self.assertFalse(any(b.has_unreadable_content for b in blocks))

    def test_cover_text_and_unread_image_never_prove_absence(self):
        case = review.DocumentReviewTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        doc = Document()
        doc.add_paragraph("표지")
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+cY2QAAAAASUVORK5CYII=")
        doc.add_picture(BytesIO(png))
        doc.save(case.documents / "proof-1.docx")
        finding = case._validate_finding("MISSING", action="증빙을 제출하세요.")
        self.assertEqual(finding.status, "NEEDS_CONFIRMATION")
        self.assertIn("proof-1.docx", finding.nextAction)
