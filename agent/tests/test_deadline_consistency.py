"""The same filing time must mean the same thing in all three jobs."""

import unittest
from datetime import datetime

from docx import Document

import test_document_review as review
import test_revision_deadlines as revision
from agent.analysis import DocumentReader
from agent.contracts import InitialChecklistResult
from agent.initial_checklist import _validate_result as validate_initial
from agent.notice_loader import InitialChecklistDocuments
from agent.revision import _validate_result as validate_revision


class DeadlineConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.case = revision.RevisionDeadlineTests()
        self.case.setUp()
        self.review = review.DocumentReviewTests()
        self.review.setUp()
        self.addCleanup(self.review.doCleanups)

    def review_status(self, text, due):
        self.review.checklist["items"][0].update(
            title="제안서 제출", criteria="제안서 기한 준수", requiredDocuments=["제안서"], dueAt=due,
        )
        doc = Document()
        doc.add_paragraph(text)
        doc.save(self.review.documents / "proof-1.docx")
        return self.review._validate_finding("SATISFIED").status

    def check_initial(self, text, due):
        docs, _ = self.case.schedule_pair("최초", text)
        inputs = InitialChecklistDocuments(
            noticeVersionId="revised", current=docs.current, attachments={"body-after": None},
        )
        reader = DocumentReader.for_current(docs.current)
        reader.read_document("current", "body-after")
        ref = self.case.item.evidence[0].model_copy(update={"excerpt": text})
        item = self.case.item.model_copy(update={"evidence": [ref], "dueAt": datetime.fromisoformat(due)})
        result = InitialChecklistResult(noticeVersionId="revised", checklistItems=[item], submissionUnits=[])
        validate_initial(result, inputs, reader)

    def check_empty_revision(self, old, new):
        docs, reader = self.case.schedule_pair(old, new)
        empty = self.case.result.model_copy(update={"changes": [], "checklistItems": []})
        validate_revision(empty, docs, reader)

    def test_window_has_one_end_across_all_jobs(self):
        for text in (
            "제안서 제출기한 2026. 12. 21.(월) 14:00~16:00",
            "제안서 제출 : 2026. 12. 21.(월) 14:00~16:00 [인천관광공사 방문제출]",
            "제안서 접수기간 2026년 12월 21일 14시부터 16시까지",
            "제안서 접수기간 2026년 12월 21일 오후 2시부터 오후 4시까지",
            "제안서 제출기간 | 2026. 12. 21.(월) | 14:00~16:00 | 방문제출",
            "제안서 접수기간 2026. 12. 14. 14:00(개시) ~ 12. 21. 16:00(마감)",
        ):
            with self.subTest(text=text):
                end = "2026-12-21T07:00:00Z"
                start = "2026-12-21T14:00:00+09:00"
                self.assertEqual(self.review_status(text, end), "SATISFIED")
                self.assertEqual(self.review_status(text, start), "NEEDS_CONFIRMATION")
                self.check_initial(text, end)
                with self.assertRaises(ValueError):
                    self.check_initial(text, start)
                before = text.replace("16", "15").replace("오후 4시", "오후 3시")
                self.assertNotEqual(before, text)
                with self.assertRaisesRegex(ValueError, "제출 마감 변경"):
                    self.check_empty_revision(before, text)

    def test_seconds_and_unambiguous_korean_formats(self):
        for text in (
            "제안서 제출 마감일시 : 2026년 12월 21일 17시 00분",
            "가. 제안서 제출 마감일시 : 2026. 12. 21. 17:00",
            "제안서 제출 마감일시 : 2026. 12. 21. 17:00까지 (직접 방문)",
            "제안서 제출 마감일시 | 2026. 12. 21. 17:00 | 방문",
            "제안서 제출 마감일시 : 2026-12-21T17:00:00+09:00",
            "제안서 접수마감일시\n2026-12-21 17:00:00",
            "제안서 제출 마감일시 : 2026-12-21T08:00:00Z",
            "기술제안서 마감일시 2026.12.21 오후 5시 00분까지 제출하여야 한다.",
            "제안서 접수 마감 | 2026.12.21 | 17:00 | 온라인",
            "제안서 접수 마감 2026.12.21 17:00 (나라장터)",
            "제안서 제출기한 2026.12.21 17:00까지 (기한 엄수)",
            "제안서 제출기한 2026.12.21 17:00까지 도착분에 한함",
            "제안서 기한 2026.12.21 17:00 (본관 3층)",
        ):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ValueError, "제출 마감 변경"):
                    self.check_empty_revision(text.replace("21", "14"), text)
                self.check_initial(text, "2026-12-21T08:00:00Z")
                with self.assertRaises(ValueError):
                    self.check_initial(text, "2026-12-21T08:00:59Z")
                self.assertEqual(self.review_status(text, "2026-12-21T08:00:00Z"), "SATISFIED")
                self.assertEqual(self.review_status(text, "2026-12-21T08:00:59Z"), "NEEDS_CONFIRMATION")

    def test_equivalent_timestamps_and_difference_in_seconds(self):
        minute = "제안서 제출 마감 2026-12-21 16:00"
        self.check_empty_revision(minute, minute + ":00")
        self.check_empty_revision(minute, "제안서 제출 마감 2026-12-21T07:00:00Z")
        with self.assertRaisesRegex(ValueError, "제출 마감 변경"):
            self.check_empty_revision(minute, minute + ":59")
        self.assertEqual(self.review_status(minute + ":59", "2026-12-21T07:00:00Z"), "NEEDS_CONFIRMATION")
        self.assertEqual(self.review_status(minute + ":59", "2026-12-21T07:00:59Z"), "SATISFIED")

    def test_same_line_other_filing_is_not_a_conflict(self):
        proposal = "제안서 제출 마감 2026-12-21 16:00"
        price = "가격입찰서 제출 마감 2026-12-21 12:00"
        for text in (proposal + "  " + price, price + " | " + proposal, proposal + " / " + price):
            with self.subTest(text=text):
                self.assertEqual(self.review_status(text, "2026-12-21T07:00:00Z"), "SATISFIED")
                self.assertEqual(self.review_status(text, "2026-12-21T03:00:00Z"), "NEEDS_CONFIRMATION")
                with self.assertRaises(ValueError):
                    self.check_initial(text, "2026-12-21T03:00:00Z")
                with self.assertRaisesRegex(ValueError, "제출 마감 변경"):
                    self.check_empty_revision(text.replace("16:00", "15:00"), text)

    def test_excerpt_cannot_turn_a_range_into_a_single_time(self):
        text = "제안서 제출기한 2026.12.21 14:00~16:00"
        self.review_status(text, "2026-12-21T14:00:00+09:00")
        for excerpt in ("제안서 제출기한 2026.12.21 14:00", "2026.12.21 14:00~16:00"):
            with self.subTest(excerpt=excerpt):
                finding = self.review._validate_finding("SATISFIED", excerpt=excerpt)
                self.assertEqual(finding.status, "NEEDS_CONFIRMATION")

    def test_invalid_end_does_not_silently_turn_into_a_start_or_no_change(self):
        old = "제안서 제출 마감 2026-12-21 16:00"
        for text in ("제안서 제출 마감 2026-12-21 16:00:77", "제안서 접수기간 2026-12-21 16:00~25:00",
                     "제안서 제출 마감 2026-12-21T16:00:00+09:99"):
            with self.subTest(text=text):
                self.assertEqual(self.review_status(text, "2026-12-21T07:00:00Z"), "NEEDS_CONFIRMATION")
                with self.assertRaises(ValueError):
                    self.check_empty_revision(old, text)

    def test_scope_and_date_only(self):
        self.check_empty_revision("제안서 평가일 2026-12-20 14:00", "제안서 평가일 2026-12-21 14:00")
        self.check_empty_revision("제안서 제출 마감은 가격입찰서와 동일", "제안서 제출 마감은 가격입찰서와 동일")
        self.assertEqual(self.review_status("제안서 제출 마감 2026년 12월 20일", "2026-12-21T08:00:00Z"),
                         "NEEDS_CONFIRMATION")
