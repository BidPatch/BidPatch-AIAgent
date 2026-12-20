import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient

from agent.api import ANALYSES_PATH, create_app
from agent.contracts import (
    DocumentReviewRequest,
    DocumentReviewResult,
    InitialChecklistRequest,
    InitialChecklistResult,
    RevisionRequest,
    RevisionResult,
)
from agent.database_input import DatabaseInputError, MySQLInputSource
from agent.notice_loader import NoticeInputError, read_original
from agent.review import analyze_document_review
from agent.review_loader import ReviewInputError
from agent.revision import analyze_revision_documents
from test_api import AUTH, headers, wait_for_status
from test_notice_loader import pdf_bytes


class ViewCursor:
    """Exercise the lookup SQL using a local DB with MySQL-style named rows."""

    def __init__(self, db, queries):
        self.cursor = db.cursor()
        self.queries = queries

    def execute(self, sql, params=()):
        self.queries.append((sql, tuple(params or ())))
        self.cursor.execute(sql.replace("%s", "?"), params or ())

    @staticmethod
    def _named_row(row):
        if row is None:
            return None
        values = dict(row)
        if isinstance(values.get("due_at"), str):
            values["due_at"] = datetime.fromisoformat(values["due_at"])
        return values

    def fetchall(self):
        return [self._named_row(row) for row in self.cursor.fetchall()]

    def close(self):
        self.cursor.close()


class ViewConnection:
    def __init__(self, db, queries):
        self.db = db
        self.queries = queries
        self.closed = False

    def cursor(self):
        return ViewCursor(self.db, self.queries)

    def close(self):
        self.closed = True


class DatabaseInputTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.queries = []
        self.connections = []
        self.source = MySQLInputSource(self.connect, document_root=self.root, database_errors=(OSError,))

        self.db.executescript("""
            CREATE TABLE ai_notice_versions_v1 (
                notice_version_id INTEGER, notice_number TEXT, version_number INTEGER,
                official_revision TEXT, body_storage_key TEXT, body_source_url TEXT, bid_deadline_at TEXT
            );
            CREATE TABLE ai_notice_attachments_v1 (
                notice_version_id INTEGER, attachment_id INTEGER, file_name TEXT, storage_key TEXT,
                content_sha256 TEXT, source_url TEXT
            );
            CREATE TABLE ai_checklists_v1 (checklist_id INTEGER, notice_version_id INTEGER, status TEXT);
            CREATE TABLE ai_checklist_items_v1 (
                checklist_id INTEGER, checklist_item_id INTEGER, title TEXT, applicability TEXT,
                required_documents TEXT, criteria TEXT, due_at TEXT, submission_method TEXT, evidence TEXT,
                position INTEGER, previous_item_id INTEGER
            );
            CREATE TABLE ai_reviews_v1 (review_id INTEGER, checklist_id INTEGER);
            CREATE TABLE ai_review_documents_v1 (review_id INTEGER, document_id INTEGER, file_name TEXT, storage_key TEXT);
        """)
        originals = self.root / "originals"
        uploads = self.root / "uploads"
        originals.mkdir()
        uploads.mkdir()
        (originals / "notice-v1").write_bytes(pdf_bytes())
        self._write_docx("originals/notice-v2", "정정 공고 본문")
        attachment_hash = self._write_docx("originals/attachment-202", "정정 제안요청서")
        self._write_docx("uploads/frozen", "검토 예약 시 고정한 원본")
        self._write_docx("uploads/newer", "다른 검토에 속하는 새 서류")

        self.db.executemany("INSERT INTO ai_notice_versions_v1 VALUES (?, ?, ?, ?, ?, ?, NULL)", [
            (100, "R26BK00000001", 1, "000", "originals/notice-v0", "https://example.test/notice/0"),
            (101, "R26BK00000001", 2, "001", "originals/notice-v1", "https://example.test/notice/1"),
            (102, "R26BK00000001", 3, None, "originals/notice-v2", "https://example.test/notice/2"),
        ])
        self.db.execute("INSERT INTO ai_notice_attachments_v1 VALUES (?, ?, ?, ?, ?, ?)",
                        (102, 202, "정정 제안요청서.docx", "originals/attachment-202", attachment_hash, None))
        self.db.executemany("INSERT INTO ai_checklists_v1 VALUES (?, ?, ?)", [
            (10, 100, "READY"), (11, 101, "READY"), (12, 102, "READY"),
        ])
        self.db.executemany("INSERT INTO ai_checklist_items_v1 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            self._checklist_item(10, 401, 1, 100, 201, "이전 버전에서 승계된 근거"),
            self._checklist_item(11, 502, 2, 101, None, "PDF 원문"),
            self._checklist_item(11, 501, 1, 100, 201, "이전 버전에서 승계된 근거", 401),
            self._checklist_item(12, 503, 1, 102, 202, "현재 버전 문서", 501),
        ])
        self.db.executemany("INSERT INTO ai_reviews_v1 VALUES (?, ?)", [(800, 11), (801, 12)])
        self.db.executemany("INSERT INTO ai_review_documents_v1 VALUES (?, ?, ?, ?)", [
            (800, 301, "제안서.docx", "uploads/frozen"),
            (801, 302, "새 제안서.docx", "uploads/newer"),
        ])

    def connect(self):
        connection = ViewConnection(self.db, self.queries)
        self.connections.append(connection)
        return connection

    def _write_docx(self, key, text):
        document = Document()
        document.add_paragraph(text)
        path = self.root / key
        document.save(path)
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _checklist_item(checklist_id, item_id, position, version_id, attachment_id, quote, previous=None):
        evidence = json.dumps([{
            "noticeVersionId": version_id, "attachmentId": attachment_id, "location": "2쪽", "excerpt": quote,
        }])
        return (checklist_id, item_id, "요건", None, json.dumps(["제안서"]), "공고 기준", "2026-12-20 09:00:00",
                "전자제출", evidence, position, previous)

    def test_initial_reads_only_requested_body_and_its_attachments(self):
        (self.root / "originals/notice-v1").unlink()
        request = InitialChecklistRequest(type="INITIAL_CHECKLIST", noticeVersionId="102")

        result = self.source.load_initial_checklist(request)

        self.assertEqual(result.noticeVersionId, "102")
        self.assertEqual(result.current.notice_number, "R26BK00000001")
        self.assertIsNone(result.current.revision)
        self.assertEqual(result.current.documents[0].name, "notice-v2.docx")
        self.assertEqual([doc.blocks[0].text for doc in result.current.documents], ["정정 공고 본문", "정정 제안요청서"])
        self.assertEqual(set(result.attachments.values()), {None, "202"})
        self.assertTrue(self.connections and all(connection.closed for connection in self.connections))
        self.assertEqual({name for sql, _ in self.queries for name in re.findall(r"\bai_\w+_v1\b", sql)},
                         {"ai_notice_versions_v1", "ai_notice_attachments_v1"})
        self.assertTrue(all("%s" in sql and 102 in params for sql, params in self.queries))

    def test_database_only_bid_deadline_is_read_as_separate_korean_time_evidence(self):
        self.db.executemany("UPDATE ai_notice_versions_v1 SET bid_deadline_at=? WHERE notice_version_id=?", [
            ("2026-12-15 08:00:00", 101), ("2026-12-18 08:00:00", 102),
        ])
        pair = self.source.load_revision(RevisionRequest(type="REVISION", fromVersionId="101", toVersionId="102"))
        for snapshot, day in [(pair.previous, 15), (pair.current, 18)]:
            official = snapshot.documents[0].blocks[-1]
            self.assertEqual(official.locator, "공고 기본정보 · bid_deadline_at")
            self.assertEqual(official.text, f"입찰 마감일시 2026-12-{day} 17:00 (한국시간)")

    def test_duplicate_original_is_read_once_and_a_hash_mismatch_still_fails(self):
        request = InitialChecklistRequest(type="INITIAL_CHECKLIST", noticeVersionId="102")
        key = "originals/notice-v2"
        digest = hashlib.sha256((self.root / key).read_bytes()).hexdigest()
        self.db.execute("INSERT INTO ai_notice_attachments_v1 VALUES (102, 203, '본문.docx', ?, ?, NULL)",
                        (key, digest))
        self.db.execute("UPDATE ai_notice_attachments_v1 SET file_name='첨부파일-2' WHERE attachment_id=202")
        with patch("agent.notice_loader.read_original", wraps=read_original) as reads:
            result = self.source.load_initial_checklist(request)
        self.assertEqual(reads.call_count, 2)
        self.assertEqual([d.document_id for d in result.current.documents], ["102/body", "102/202"])
        self.assertEqual(result.attachments["102/203"], "203")
        self.assertEqual(result.duplicate_attachment_ids, {"102/body": ["203"]})
        self.assertEqual(result.current.documents[1].name, "첨부파일-2.docx")
        self.db.execute("UPDATE ai_notice_attachments_v1 SET content_sha256=? WHERE attachment_id=203", ("a"*64,))
        with self.assertRaises(NoticeInputError) as caught:
            self.source.load_initial_checklist(request)
        self.assertEqual(caught.exception.code, "DOCUMENT_HASH_MISMATCH")

    def test_revision_reads_consecutive_stored_versions_and_preserves_checklist_evidence_ids(self):
        request = RevisionRequest(type="REVISION", fromVersionId="101", toVersionId="102")

        result = self.source.load_revision(request)

        self.assertEqual((result.fromVersionId, result.toVersionId), ("101", "102"))
        self.assertEqual(result.previous.revision, "001")
        self.assertEqual(result.previous.documents[0].name, "notice-v1.pdf")
        self.assertEqual(result.previous.documents[0].blocks[0].locator, "2쪽")
        self.assertEqual(result.previous.documents[0].blocks[0].text, "Submission deadline")
        self.assertEqual(result.current.documents[1].blocks[0].text, "정정 제안요청서")
        self.assertEqual(result.previousChecklist.id, "11")
        self.assertEqual(result.previousChecklist.noticeVersionId, "101")
        self.assertEqual([item.id for item in result.previousChecklist.items], ["501", "502"])
        previous, following = result.previousChecklist.items
        self.assertEqual(previous.previousItemId, "401")
        self.assertEqual((previous.evidence[0].noticeVersionId, previous.evidence[0].attachmentId), ("100", "201"))
        self.assertIsNone(following.evidence[0].attachmentId)
        self.assertEqual(previous.requiredDocuments, ["제안서"])
        self.assertEqual(previous.dueAt, datetime(2026, 12, 20, 9, tzinfo=timezone.utc))

    def test_revision_skips_nonready_prior_checklist_and_rejects_nonconsecutive_versions(self):
        request = RevisionRequest(type="REVISION", fromVersionId="101", toVersionId="102")
        self.db.execute("UPDATE ai_checklists_v1 SET status = 'QUEUED' WHERE checklist_id = 11")
        self.assertIsNone(self.source.load_revision(request).previousChecklist)

        self.db.execute("UPDATE ai_notice_versions_v1 SET version_number = 4 WHERE notice_version_id = 102")
        with self.assertRaises((DatabaseInputError, NoticeInputError)) as error:
            self.source.load_revision(request)
        self.assertEqual(error.exception.code, "NON_CONSECUTIVE_NOTICE_VERSIONS")

    def test_review_reads_pinned_prior_checklist_and_only_its_document_ids(self):
        (self.root / "uploads/newer").unlink()
        request = DocumentReviewRequest(type="DOCUMENT_REVIEW", reviewId="800")

        result = self.source.load_review(request)

        self.assertEqual(result.review_id, "800")
        self.assertEqual(result.checklist.id, "11")
        self.assertEqual(result.checklist.noticeVersionId, "101")
        self.assertEqual([doc.document_id for doc in result.documents], ["301"])
        self.assertEqual(result.documents[0].blocks[0].text, "검토 예약 시 고정한 원본")
        self.assertEqual(sum("ai_checklist_items_v1" in sql and params == (10,)
                             for sql, params in self.queries), 1)

    def test_current_version_review_does_not_fetch_history(self):
        self.source.load_review(DocumentReviewRequest(type="DOCUMENT_REVIEW", reviewId="801"))
        self.assertFalse(any("ai_notice_versions_v1" in sql for sql, _ in self.queries))

    def test_older_evidence_must_be_owned_by_the_linked_ready_item(self):
        request = DocumentReviewRequest(type="DOCUMENT_REVIEW", reviewId="801")
        ref = {"noticeVersionId": 100, "attachmentId": 201, "location": "2쪽", "excerpt": "이전 버전에서 승계된 근거"}

        def load(owner, **updates):
            self.db.execute("UPDATE ai_checklist_items_v1 SET previous_item_id=?, evidence=? WHERE checklist_id=12",
                            (owner, json.dumps([{**ref, **updates}])))
            return self.source.load_review(request)

        self.assertEqual(load(501).checklist.items[0].evidence[0].noticeVersionId, "100")
        for owner, change in [(502, {}), (401, {}), (None, {}), (501, {"noticeVersionId": 999}),
                              (501, {"location": "3쪽"}), (501, {"excerpt": "승계된 근거"}),
                              (501, {"attachmentId": None})]:
            with self.subTest(owner=owner, change=change), self.assertRaises(ReviewInputError):
                load(owner, **change)
        self.db.execute("UPDATE ai_checklists_v1 SET status='FAILED' WHERE checklist_id=11")
        with self.assertRaises(ReviewInputError):
            load(501)

    def test_direct_predecessor_owner_cannot_be_replaced_with_another_valid_id(self):
        request = DocumentReviewRequest(type="DOCUMENT_REVIEW", reviewId="801")
        sharing = json.dumps([{"noticeVersionId": 101, "attachmentId": None, "location": "2쪽",
                               "excerpt": "Submission deadline"}])
        self.db.execute("UPDATE ai_checklist_items_v1 SET evidence=? WHERE checklist_item_id IN (502, 503)",
                        (sharing,))
        with self.assertRaises(ReviewInputError):
            self.source.load_review(request)
        self.db.execute("UPDATE ai_checklist_items_v1 SET evidence=? WHERE checklist_item_id=501", (sharing,))
        self.assertEqual(self.source.load_review(request).checklist.items[0].previousItemId, "501")

    def test_partial_revision_without_ready_checklist_can_feed_a_pinned_review(self):
        original = "KWCAG 2.2를 준수하고 하자보수는 1년 무상으로 한다."
        update = "하자보수 기간만 2년으로 연장한다."
        criteria = "KWCAG 2.2 준수 및 2년 무상 하자보수"
        self._write_docx("originals/notice-v1", original)
        digest = self._write_docx("originals/attachment-202", update)
        self.db.execute("UPDATE ai_notice_attachments_v1 SET content_sha256=? WHERE attachment_id=202", (digest,))
        self._write_docx("uploads/newer", "KWCAG 2.2를 준수하고 1년간 무상 하자보수를 제공합니다.")
        self.db.execute("UPDATE ai_checklists_v1 SET status = 'QUEUED' WHERE checklist_id = 11")
        pair = self.source.load_revision(RevisionRequest(type="REVISION", fromVersionId="101", toVersionId="102"))

        def make_agent(**options):
            list_documents, read_document = options["tools"]

            def invoke(_):
                quotes = {}
                for doc in list_documents():
                    block = read_document(doc["source"], doc["document_id"])["blocks"][0]
                    quotes[doc["document_id"]] = {"blockId": block["blockId"], "excerpt": block["text"]}
                before, after = quotes["101/body"], quotes["102/202"]
                fields = dict(applicability=None, requiredDocuments=[], dueAt=None,
                              submissionMethod=None, previousItemId=None)
                return {"structured_response": {
                    "fromVersionId": "101", "toVersionId": "102", "submissionUnits": [],
                    "changes": [dict(category="REQUIREMENT", kind="UPDATED", summary="하자보수 기간 연장",
                                     beforeEvidence=[before], afterEvidence=[after],
                                     previousItemIds=[], newItemPositions=[1])],
                    "checklistItems": [
                        dict(fields, position=1, title="접근성 및 하자보수", criteria=criteria, evidence=[before, after]),
                        dict(fields, position=2, title="접근성 기준", criteria="KWCAG 2.2 준수", evidence=[before]),
                    ],
                }}
            return SimpleNamespace(invoke=invoke)

        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}),
            patch("deepagents.create_deep_agent", side_effect=make_agent),
            patch("deepagents.register_harness_profile"),
            patch("langchain_openai.ChatOpenAI"),
            patch("agent.evidence.request_repair", side_effect=AssertionError("unexpected repair")),
        ):
            result = analyze_revision_documents(pair)
        change, = result.changes
        self.assertEqual(result.checklistItems[0].evidence, change.beforeEvidence + change.afterEvidence)
        self.assertEqual(result.checklistItems[1].evidence, change.beforeEvidence)

        self.db.execute("DELETE FROM ai_checklist_items_v1 WHERE checklist_id = 12")
        for item in result.checklistItems:
            evidence = json.dumps([ref.model_dump() for ref in item.evidence])
            self.db.execute("INSERT INTO ai_checklist_items_v1 VALUES (12, ?, ?, NULL, '[]', ?, NULL, NULL, ?, ?, NULL)",
                            (502 + item.position, item.title, item.criteria, evidence, item.position))
        review = self.source.load_review(DocumentReviewRequest(type="DOCUMENT_REVIEW", reviewId="801"))
        self.assertEqual([item.evidence for item in review.checklist.items],
                         [item.evidence for item in result.checklistItems])

        def review_agent(**options):
            list_items, list_documents, read_document = options["tools"]

            def invoke(request):
                self.assertIn("noticeVersionId 102", request["messages"][0]["content"])
                warranty, accessibility = list_items()
                self.assertEqual(warranty["criteria"], criteria)
                self.assertEqual([r["excerpt"] for r in warranty["evidence"]], [original, update])
                doc, = list_documents()
                block, = read_document(doc["document_id"])["blocks"]
                quote = {"blockId": block["blockId"], "excerpt": block["text"]}
                return {"structured_response": {"reviewId": "801", "items": [
                    dict(checklistItemId=warranty["id"], status="NEEDS_UPDATE", reason="1년으로 기재됨",
                         nextAction="무상 하자보수 기간을 2년으로 수정", documentEvidence=[quote]),
                    dict(checklistItemId=accessibility["id"], status="SATISFIED", reason="기준 충족",
                         nextAction=None, documentEvidence=[quote]),
                ]}}

            return SimpleNamespace(invoke=invoke)

        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}),
            patch("deepagents.create_deep_agent", side_effect=review_agent),
            patch("deepagents.register_harness_profile"),
            patch("langchain_openai.ChatOpenAI"),
            patch("agent.evidence.request_repair", side_effect=AssertionError("unexpected repair")),
        ):
            findings = analyze_document_review(review).items
        self.assertEqual(findings[0].status, "NEEDS_UPDATE")
        self.assertEqual(findings[0].noticeEvidence, change.beforeEvidence + change.afterEvidence)
        self.assertEqual(findings[1].noticeEvidence, change.beforeEvidence)

    def test_unlinked_history_requires_the_exact_predecessor_and_its_attachment(self):
        request = DocumentReviewRequest(type="DOCUMENT_REVIEW", reviewId="801")
        self._write_docx("old", "확인한 원문")
        self.db.execute("INSERT INTO ai_notice_attachments_v1 VALUES (101, 211, '구 첨부', 'old', NULL, NULL)")
        self.db.execute("INSERT INTO ai_notice_versions_v1 VALUES (103, '다른 공고', 1, NULL, 'other', NULL, NULL)")

        def load(version, attachment, location="본문 문단 1", excerpt="원문"):
            refs = [{"noticeVersionId": v, "attachmentId": a, "location": location, "excerpt": excerpt}
                    for v, a in [(102, 202), (version, attachment)]]
            self.db.execute("UPDATE ai_checklist_items_v1 SET previous_item_id=NULL, evidence=? WHERE checklist_id=12",
                            (json.dumps(refs),))
            return self.source.load_review(request)

        self.assertEqual(load(101, 211).checklist.items[0].evidence[1].attachmentId, "211")
        for version, attachment in [(101, 202), (103, None), (100, 211)]:
            with self.subTest(version=version, attachment=attachment), self.assertRaises(ReviewInputError):
                load(version, attachment)
        with self.assertRaises(ReviewInputError):
            load(101, 211, location="2쪽")
        with self.assertRaises(ReviewInputError):
            load(101, 211, excerpt="위조 인용")
        self.db.execute("UPDATE ai_notice_versions_v1 SET version_number=4 WHERE notice_version_id=102")
        with self.assertRaises(ReviewInputError):
            load(101, None)

    def test_review_fails_instead_of_dropping_an_out_of_scope_pin(self):
        self.db.execute("INSERT INTO ai_review_documents_v1 VALUES (800, 303, NULL, NULL)")
        request = DocumentReviewRequest(type="DOCUMENT_REVIEW", reviewId="800")

        with self.assertRaises(DatabaseInputError) as error:
            self.source.load_review(request)

        self.assertEqual(error.exception.code, "INVALID_DATABASE_INPUT")
        self.assertFalse(error.exception.retryable)

    def test_preserves_distinct_shared_file_errors(self):
        initial = InitialChecklistRequest(type="INITIAL_CHECKLIST", noticeVersionId="102")
        (self.root / "originals/attachment-202").write_text("changed", encoding="utf-8")
        with self.assertRaises(NoticeInputError) as mismatch:
            self.source.load_initial_checklist(initial)
        self.assertEqual(mismatch.exception.code, "DOCUMENT_HASH_MISMATCH")

        review = DocumentReviewRequest(type="DOCUMENT_REVIEW", reviewId="800")
        (self.root / "uploads/frozen").unlink()
        with self.assertRaises(ReviewInputError) as missing:
            self.source.load_review(review)
        self.assertEqual(missing.exception.code, "DOCUMENT_NOT_FOUND")

    def test_rejects_noncanonical_ids_without_interpolating_them(self):
        for raw_id in ("001", "example-notice"):
            with self.subTest(raw_id=raw_id), self.assertRaises(DatabaseInputError) as error:
                self.source.load_initial_checklist(InitialChecklistRequest(type="INITIAL_CHECKLIST", noticeVersionId=raw_id))
            self.assertFalse(error.exception.retryable)
        self.assertEqual(self.queries, [])

    def test_database_transport_failure_is_retryable(self):
        def connect():
            raise OSError("temporary test database outage")

        source = MySQLInputSource(connect, document_root=self.root, database_errors=(OSError,))
        with self.assertRaises(DatabaseInputError) as error:
            source.load_initial_checklist(InitialChecklistRequest(type="INITIAL_CHECKLIST", noticeVersionId="102"))
        self.assertTrue(error.exception.retryable)

    def test_fastapi_resolves_spring_ids_through_the_configured_database_source(self):
        def initial(documents, *, model_name):
            self.assertEqual(documents.current.documents[0].blocks[0].text, "정정 공고 본문")
            return InitialChecklistResult(noticeVersionId=documents.noticeVersionId, checklistItems=[], submissionUnits=[])

        def revise(documents, *, model_name):
            self.assertEqual(documents.previous.documents[0].name, "notice-v1.pdf")
            self.assertEqual(documents.previousChecklist.id, "11")
            return RevisionResult(fromVersionId=documents.fromVersionId, toVersionId=documents.toVersionId,
                                  changes=[], checklistItems=[], submissionUnits=[])

        def review(inputs, *, model_name):
            self.assertEqual(inputs.documents[0].blocks[0].text, "검토 예약 시 고정한 원본")
            return DocumentReviewResult(reviewId=inputs.review_id, items=[])

        app = create_app(job_db=self.root / "jobs.sqlite3", service_token=AUTH["Authorization"].split()[1])
        configuration = {"BIDPATCH_INPUT_SOURCE": "mysql", "OPENAI_API_KEY": "test-key"}
        with (
            patch.dict(os.environ, configuration),
            patch("agent.analysis_service.configured_mysql_source", return_value=self.source),
            patch("agent.analysis_service.analyze_initial_checklist", side_effect=initial),
            patch("agent.analysis_service.analyze_revision_documents", side_effect=revise),
            patch("agent.analysis_service.analyze_document_review", side_effect=review),
            TestClient(app) as client,
        ):
            for payload in (
                {"type": "INITIAL_CHECKLIST", "noticeVersionId": "102"},
                {"type": "REVISION", "fromVersionId": "101", "toVersionId": "102"},
                {"type": "DOCUMENT_REVIEW", "reviewId": "800"},
            ):
                with self.subTest(kind=payload["type"]):
                    receipt = client.post(ANALYSES_PATH, json=payload, headers=headers(payload["type"]))
                    self.assertEqual(receipt.status_code, 202)
                    result = wait_for_status(client, receipt.headers["Location"], "SUCCEEDED")
                    self.assertEqual(result["type"], payload["type"])
                    self.assertEqual({key: result["result"][key] for key in payload if key != "type"},
                                     {key: value for key, value in payload.items() if key != "type"})
