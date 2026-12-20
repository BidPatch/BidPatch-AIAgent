"""Paging, source offsets and quotation checks independent of the model."""

import json
import os
import unittest
from unittest.mock import patch

from agent.analysis import (
    Document, DocumentBlock, DocumentReader, Snapshot, prepare_document_for_reading, read_document_page,
)
from agent.citations import contains_quote
from agent.review import ReviewReader
from agent.review_loader import ReviewChecklist, ReviewInput
from agent.validation import ValidationIssue


class PagingIntegrityTests(unittest.TestCase):
    @staticmethod
    def readers(document, size):
        notice = DocumentReader.for_current(
            Snapshot(notice_number="n", revision=None, documents=[document]), page_blocks=size,
        )
        review = ReviewReader(ReviewInput(
            "r", ReviewChecklist(id="c", noticeVersionId="v", status="READY", items=[]), [document],
        ), page_blocks=size)
        return [(notice, lambda start: notice.read_document("current", "d", start)),
                (review, lambda start: review.read_document("d", start))]

    def test_config_is_pinned_and_bad_selections_fail_before_reading(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(DocumentReader({}).page_blocks, 30)
            os.environ["BIDPATCH_PAGE_BLOCKS"] = "200"
            reader = DocumentReader({})
            page, _ = read_document_page([DocumentBlock(locator=str(i), text="항목") for i in range(201)], 1, 1)
            self.assertEqual(len(page), 200)
            for value in ("", "0", " 30", "31", "030", "200.0"):
                os.environ["BIDPATCH_PAGE_BLOCKS"] = value
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "BIDPATCH_PAGE_BLOCKS"):
                    DocumentReader({})
            self.assertEqual(reader.page_blocks, 200)
            del os.environ["BIDPATCH_PAGE_BLOCKS"]
            os.environ["CP9_HOSPITAL_PAGING"] = "1"
            with self.assertRaisesRegex(ValueError, "BIDPATCH_PAGE_BLOCKS=200"):
                DocumentReader({})

    def test_oversized_metadata_does_not_mark_a_block_as_delivered(self):
        doc = Document(document_id="d", name="긴" * 32_000, blocks=[DocumentBlock(locator="L", text="항목")])
        for reader, read in self.readers(doc, 30):
            with self.assertRaises(ValidationIssue) as caught:
                read(1)
            self.assertEqual((caught.exception.reason_code, caught.exception.position), ("CONTEXT_LIMIT", 1))
            self.assertFalse(reader.read_blocks)

    def test_coverage_cursor_order_and_byte_for_byte_payloads(self):
        for count, text in [(31, "근거"), (201, "본문"), (37, '"\n' * 1999 + "끝")]:
            blocks = [DocumentBlock(locator=f"L{i}", text=text) for i in range(count)]
            blocks[-1].mark_inline_gap()
            doc = Document(document_id="d", name="증빙", blocks=blocks).pin_source("private-key", "a" * 64)
            baseline = None
            for size in (30, 200):
                for reader, read in self.readers(doc, size):
                    with self.subTest(count=count, size=size, reader=type(reader).__name__):
                        (listed,) = reader.list_documents()
                        self.assertNotIn("private-key", str(listed))
                        self.assertTrue(listed["partial"])
                        self.assertFalse(reader.read_text)
                        starts = listed["page_starts"]
                        if len(text) < 10:
                            self.assertEqual(starts, list(range(1, count + 1, size)))
                        else:
                            self.assertLess(starts[1], size + 1)
                        missing = starts[len(starts) // 2]
                        pages = {}
                        for cursor in [*reversed(starts), *starts]:
                            if cursor != missing:
                                pages[cursor] = read(cursor)
                        self.assertFalse(reader.all_blocks_read)
                        pages[missing] = read(missing)
                        self.assertTrue(reader.all_blocks_read)
                        self.assertEqual([pages[s]["next_block"] for s in starts], starts[1:] + [None])
                        for page in pages.values():
                            encoded = json.dumps(page, ensure_ascii=False)
                            self.assertLessEqual(len(encoded), 32_000)
                            self.assertNotIn("private-key", encoded)
                        payload = [b for s in starts for b in pages[s]["blocks"]]
                        self.assertEqual([b["blockId"] for b in payload], [f"B1.{i}" for i in range(1, count + 1)])
                        self.assertTrue(payload[-1]["partial"])
                        if baseline is None:
                            baseline = payload
                        self.assertEqual(payload, baseline)

    def test_numeric_edges_use_original_offsets_in_both_directions(self):
        for number, clipped in [("12건", "2건"), ("2.21", "2.2"), ("11:00:59", "11:00")]:
            source = "가" * 3999 + number
            original = DocumentBlock(locator="원문", text=source)
            original.mark_inline_gap()
            doc = Document(document_id="d", name="서류", blocks=[original])
            chunks = prepare_document_for_reading(doc).blocks
            self.assertEqual(len(chunks), 2)
            self.assertFalse(contains_quote(source, clipped))
            self.assertFalse(contains_quote(chunks[1].text, clipped))
            self.assertTrue(contains_quote(chunks[1].text, number, chunks[1]))
            self.assertEqual("".join(block.text for block in chunks), source)
            for block in chunks:
                self.assertEqual(block.original_locator, "원문")
                self.assertTrue(block.has_inline_gap)
                self.assertLessEqual(len(block.text), 4000)
                self.assertEqual(source[block.start_offset:block.end_offset], block.text)
                self.assertNotIn("original_text", block.tool_payload())

        # Even an unavoidable split in a long number cannot validate a cut
        # prefix/suffix. An independent occurrence remains eligible.
        original = DocumentBlock(locator="L", text="1" * 4000 + "2건")
        doc = Document(document_id="d", name="서류", blocks=[original])
        left, right = prepare_document_for_reading(doc).blocks
        self.assertFalse(contains_quote(left.text, left.text, left))
        self.assertFalse(contains_quote(right.text, "2건", right))
        independent = DocumentBlock(locator="L", text="12건\n  2건").slice("L2", 1, 8)
        self.assertTrue(contains_quote(independent.text, "2건", independent))
        source = DocumentBlock(locator="L", text="1,200원")
        right = source.slice("L2", 1, 6)
        left = source.slice("L1", 0, 2)
        self.assertFalse(contains_quote(right.text, "200원", right))
        self.assertFalse(contains_quote(left.text, "1", left))
