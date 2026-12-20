"""Recheck all delivered documents before making a definitive decision."""

import unittest

from agent.analysis import Document, DocumentBlock
from agent.contracts import DocumentEvidence, DocumentReviewItem, DocumentReviewResult, StoredChecklist
from agent.review import ReviewReader, _validate_result
from agent.review_loader import ReviewInput
from agent.validation import ValidationIssue


def check(texts, *, title="웹 접근성 KWCAG 2.2", due=None, method=None, status="SATISFIED",
          cite=0, read_count=2, partial=False, quote=None, action=None):
    documents = [
        Document(document_id=str(i), name=f"서류{i}", blocks=[DocumentBlock(locator=f"L{i}", text=text)])
        for i, text in enumerate(texts)
    ]
    if partial:
        documents[cite].blocks[0].mark_inline_gap()
    item = dict(id="1", title=title, criteria=title, dueAt=due, applicability=None, submissionMethod=method,
                requiredDocuments=[], position=1, previousItemId=None,
                evidence=[dict(noticeVersionId="v", attachmentId=None, location="L", excerpt=title)])
    stored = StoredChecklist(id="cl", noticeVersionId="v", status="READY", items=[item])
    inputs = ReviewInput("r", stored, documents)
    reader = ReviewReader(inputs)
    reader.list_checklist_items()
    for doc in reversed(documents[:read_count]):
        reader.read_document(doc.document_id)
    evidence = DocumentEvidence(documentId=str(cite), location=f"L{cite}", excerpt=quote or texts[cite])
    finding = DocumentReviewItem(checklistItemId="1", status=status, reason="검토", nextAction=action,
                                 noticeEvidence=[], documentEvidence=[evidence])
    return _validate_result(DocumentReviewResult(reviewId="r", items=[finding]), inputs, reader).items[0]


class ReviewScopeTests(unittest.TestCase):
    versions = ("구본 KWCAG 2.2", "최종본 KWCAG 2.1")

    def test_some_missing_and_all_confirmation_only(self):
        for status in ("SATISFIED", "NEEDS_UPDATE", "MISSING"):
            with self.subTest(status=status), self.assertRaises(ValidationIssue) as error:
                check(self.versions, read_count=1, status=status, action="확인")
            self.assertEqual(error.exception.reason_code, "READ_INCOMPLETE")
        self.assertEqual(check(self.versions, read_count=1, status="NEEDS_CONFIRMATION").status, "NEEDS_CONFIRMATION")

    def test_uncited_and_cited_version_disagreement(self):
        for cite in (0, 1):
            finding = check(self.versions, cite=cite)
            self.assertEqual(finding.status, "NEEDS_CONFIRMATION")
            self.assertEqual(finding.documentEvidence[0].location, f"L{cite}")
            self.assertIn("서류0 L0", finding.nextAction)
            self.assertIn("서류1 L1", finding.nextAction)
        self.assertEqual(check(self.versions, status="NEEDS_UPDATE", action="확인").status, "NEEDS_CONFIRMATION")
        self.assertEqual(check(["KWCAG 2.1"], status="NEEDS_UPDATE", action="고치기").status, "NEEDS_UPDATE")

    def test_other_standard_scope_and_examples_do_not_contradict(self):
        for other in ("WCAG 2.1", "다른 사업의 KWCAG 2.1", "예시 KWCAG 2.1", "모바일 앱 KWCAG 2.1",
                      "전년도 계약 KWCAG 2.1", "계약 기간 2026.11.21"):
            with self.subTest(other=other):
                self.assertEqual(check([self.versions[0], other]).status, "SATISFIED")
        self.assertEqual(check(["관리자 KWCAG 2.2", "대국민 KWCAG 2.1"]).status, "SATISFIED")

    def test_two_contradictory_nonmatching_versions_still_need_confirmation(self):
        finding = check(["본 사업 KWCAG 2.0", "본 사업 KWCAG 2.1"], status="NEEDS_UPDATE", action="수정")
        self.assertEqual(finding.status, "NEEDS_CONFIRMATION")

    def test_contradictory_deadlines_need_same_subject_and_channel(self):
        first = "전자 제안서 제출 마감 2026.11.21 17:00"
        args = dict(title="제안서 제출", due="2026-11-21T08:00:00Z", method="온라인")
        for other in ("방문 제안서 제출 마감 2026.11.21 18:00", "가격입찰서 제출 마감 2026.11.21 18:00",
                      "예시 전자 제안서 제출 마감 2026.11.21 18:00", "제안서 평가 2026.11.21 18:00"):
            with self.subTest(other=other):
                self.assertEqual(check([first, other], **args).status, "SATISFIED")
        problem = check([first, first + ":05"], **args)
        self.assertEqual(problem.status, "NEEDS_CONFIRMATION")
        self.assertIn("서류1 L1", problem.nextAction)

    def test_no_downgrade_can_hide_invalid_actions_or_forged_text(self):
        for status in ("NEEDS_UPDATE", "MISSING"):
            with self.assertRaisesRegex(ValidationIssue, "후속 조치"):
                check(self.versions, status=status, partial=True)
        with self.assertRaises(ValidationIssue) as error:
            check(self.versions, partial=True, quote="KWCAG 2.2 최종본")
        self.assertEqual(error.exception.reason_code, "QUOTE_MISMATCH")
