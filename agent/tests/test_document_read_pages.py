import json
import unittest
from functools import partial

from agent.analysis import AnalysisRequest, Document, DocumentBlock, DocumentReader, Snapshot
from agent.contracts import DocumentReviewItem, DocumentReviewResult
from agent.review import ReviewReader, _validate_result
from agent.review_loader import ReviewChecklist, ReviewChecklistItem, ReviewInput


FINAL_EXCERPT = "본 사업은 단독 입찰로 참여합니다."
LONG_PARAGRAPH = "검토용본문" * 25_000 + FINAL_EXCERPT
LONG_DOCUMENT = Document(
    document_id="long-document",
    name="입찰서.docx",
    blocks=[DocumentBlock(locator="본문 문단 1", text=LONG_PARAGRAPH)],
)


class DocumentReadPagesTests(unittest.TestCase):
    def read_pages(self, read_page, first_page):
        pages = [first_page]
        start = 1
        while next_block := pages[-1]["next_block"]:
            self.assertGreater(next_block, start)
            pages.append(read_page(next_block))
            start = next_block
        return pages

    def assert_complete_bounded_pages(self, pages):
        self.assertGreater(len(pages), 1)
        for page in pages:
            # Deep Agents offloads tool responses larger than 80,000 characters.
            self.assertLess(len(json.dumps(page, ensure_ascii=False)), 80_000)
        blocks = [block for page in pages for block in page["blocks"]]
        self.assertEqual("".join(block["text"] for block in blocks), LONG_PARAGRAPH)
        self.assertEqual(len({block["locator"] for block in blocks}), len(blocks))
        return blocks[-1]["locator"]

    def test_review_requires_reading_later_pages_to_use_their_evidence(self):
        item = ReviewChecklistItem(
            id="agreement",
            title="공동수급협정서",
            applicability="공동 입찰로 참여하는 경우",
            requiredDocuments=["공동수급협정서"],
            criteria=None,
            dueAt=None,
            submissionMethod=None,
            evidence=[],
            position=1,
            previousItemId=None,
        )
        checklist = ReviewChecklist(id="checklist", noticeVersionId="version", status="READY", items=[item])
        inputs = ReviewInput(review_id="review", checklist=checklist, documents=[LONG_DOCUMENT])
        complete_reader = ReviewReader(inputs)
        complete_reader.list_checklist_items()
        complete_read = partial(complete_reader.read_document, LONG_DOCUMENT.document_id)
        last_locator = self.assert_complete_bounded_pages(self.read_pages(complete_read, complete_read(1)))

        partial_reader = ReviewReader(inputs)
        partial_reader.list_checklist_items()
        first = partial_reader.read_document(LONG_DOCUMENT.document_id)
        self.assertFalse(any(FINAL_EXCERPT in block["text"] for block in first["blocks"]))
        missing = DocumentReviewItem(
            checklistItemId=item.id,
            status="MISSING",
            reason="협정서를 확인하지 못했습니다.",
            nextAction="협정서를 확인해 주세요.",
            noticeEvidence=[],
            documentEvidence=[],
        )
        with self.assertRaises(ValueError):
            _validate_result(DocumentReviewResult(reviewId=inputs.review_id, items=[missing]), inputs, partial_reader)

        satisfied = DocumentReviewItem(
            checklistItemId=item.id,
            status="SATISFIED",
            reason="단독 입찰이라 협정서 제출 대상이 아닙니다.",
            nextAction=None,
            noticeEvidence=[],
            documentEvidence=[{
                "documentId": LONG_DOCUMENT.document_id,
                "location": last_locator,
                "excerpt": FINAL_EXCERPT,
            }],
        )
        result = DocumentReviewResult(reviewId=inputs.review_id, items=[satisfied])
        with self.assertRaises(ValueError):
            _validate_result(result, inputs, partial_reader)
        self.assertEqual(_validate_result(result, inputs, complete_reader), result)

    def test_revision_can_read_an_oversized_block_through_all_pages(self):
        original = Document(
            document_id="original",
            name="공고문.docx",
            blocks=[DocumentBlock(locator="본문 문단 1", text="최초 입찰 공고입니다.")],
        )
        reader = DocumentReader(AnalysisRequest(
            previous=Snapshot(notice_number="notice", revision="000", documents=[original]),
            current=Snapshot(notice_number="notice", revision="001", documents=[LONG_DOCUMENT]),
        ))
        read_current = partial(reader.read_document, "current", LONG_DOCUMENT.document_id)
        first = read_current(1)
        self.assertFalse(any(FINAL_EXCERPT in block["text"] for block in first["blocks"]))
        pages = self.read_pages(read_current, first)
        last_locator = self.assert_complete_bounded_pages(pages)
        self.assertIn(("current", LONG_DOCUMENT.document_id, last_locator), reader.read_locations)
