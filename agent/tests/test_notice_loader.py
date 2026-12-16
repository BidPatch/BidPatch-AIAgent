import hashlib
import json
import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from agent.api import ANALYSES_PATH, create_app
from agent.contracts import InitialChecklistRequest, InitialChecklistResult, RevisionRequest, RevisionResult
from agent.document_parser import DocumentParseError, parse_document
from agent.notice_loader import NoticeInputError, load_initial_checklist_documents, load_revision_documents
from test_api import AUTH, headers, wait_for_status


def pdf_bytes(*, first_page_contents=None):
    writer = PdfWriter()
    first = writer.add_blank_page(width=200, height=200)
    if first_page_contents is not None:
        graphics = DecodedStreamObject()
        graphics.set_data(first_page_contents)
        first.replace_contents(graphics)
    page = writer.add_blank_page(width=200, height=200)
    name = NameObject
    font = DictionaryObject({name("/Subtype"): name("/Type1"), name("/BaseFont"): name("/Helvetica")})
    page[name("/Resources")] = DictionaryObject({name("/Font"): DictionaryObject({name("/F1"): font})})
    contents = DecodedStreamObject()
    contents.set_data(b"BT /F1 12 Tf 20 160 Td (Submission deadline) Tj ET")
    page.replace_contents(contents)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def docx_bytes():
    document = Document()
    document.add_paragraph("개발 범위")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "SFR-009"
    table.cell(0, 1).text = "웹 접근성 기준 준수"
    document.add_paragraph("제안서 제출")
    output = BytesIO()
    document.save(output)
    return output.getvalue()


class NoticeLoaderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "originals"
        self.root.mkdir()
        self.manifest = self.root.parent / "notices.json"
        self.request = RevisionRequest(type="REVISION", fromVersionId="nv_01", toVersionId="nv_02")
        self.body = self.write_file("body", "공고문.pdf", pdf_bytes())
        self.attachment = self.write_file("rfp", "제안요청서.docx", docx_bytes())
        self.versions = [
            {
                "id": f"nv_0{number}",
                "notice_number": "DEMO-001",
                "version_number": number,
                "official_revision": "001",
                "body": {**self.body},
                "attachments": [{**self.attachment}] if number == 2 else [],
            }
            for number in (1, 2)
        ]

    def write_file(self, document_id, file_name, data):
        # Storage keys can be extensionless while file names retain the original format.
        (self.root / document_id).write_bytes(data)
        return {
            "id": document_id,
            "file_name": file_name,
            "storage_key": document_id,
            "content_sha256": hashlib.sha256(data).hexdigest(),
        }

    def write_manifest(self):
        self.manifest.write_text(json.dumps({"versions": self.versions}, ensure_ascii=False), encoding="utf-8")

    def load(self):
        self.write_manifest()
        return load_revision_documents(self.request, manifest_path=self.manifest, document_root=self.root)

    def test_pdf_and_docx_source_locations(self):
        (page,) = parse_document(pdf_bytes(), "공고문.PDF")
        self.assertEqual((page.locator, page.text), ("2쪽", "Submission deadline"))
        blocks = parse_document(docx_bytes(), "제안요청서.docx")
        self.assertEqual([block.locator for block in blocks], ["본문 문단 1", "표 1 1행", "본문 문단 2"])
        self.assertEqual(blocks[1].text, "SFR-009 | 웹 접근성 기준 준수")

    def test_review_pdf_rejects_unreadable_content_pages_but_accepts_blank_pages(self):
        (page,) = parse_document(pdf_bytes(), "proof.pdf", require_pdf_text_on_content_pages=True)
        self.assertEqual(page.locator, "2쪽")

        mixed = pdf_bytes(first_page_contents=b"20 20 80 80 re f")
        self.assertEqual(len(parse_document(mixed, "notice.pdf")), 1)
        with self.assertRaises(DocumentParseError) as error:
            parse_document(mixed, "proof.pdf", require_pdf_text_on_content_pages=True)
        self.assertEqual(error.exception.code, "DOCUMENT_TEXT_UNAVAILABLE")
        self.assertIn("1쪽", str(error.exception))

    def test_review_pdf_accepts_blank_pages_with_only_graphics_state(self):
        data = pdf_bytes(first_page_contents=b"q 1 0 0 1 10 10 cm Q")
        (page,) = parse_document(data, "proof.pdf", require_pdf_text_on_content_pages=True)
        self.assertEqual(page.locator, "2쪽")

    def test_notice_loading_rejects_a_content_page_that_has_no_extractable_text(self):
        mixed = pdf_bytes(first_page_contents=b"20 20 80 80 re f")
        self.versions[0]["attachments"] = [self.write_file("mixed", "혼합 첨부.pdf", mixed)]
        self.write_manifest()

        initial = InitialChecklistRequest(type="INITIAL_CHECKLIST", noticeVersionId="nv_01")
        for loader, request in ((load_initial_checklist_documents, initial), (load_revision_documents, self.request)):
            with self.subTest(type=request.type), self.assertRaises(NoticeInputError) as error:
                loader(request, manifest_path=self.manifest, document_root=self.root)
            self.assertEqual(error.exception.code, "DOCUMENT_TEXT_UNAVAILABLE")
            self.assertIn("혼합 첨부.pdf", str(error.exception))
            self.assertIn("1쪽", str(error.exception))

    def test_checks_stored_versions_and_preserves_source_ids(self):
        documents = self.load()
        self.assertEqual(documents.previous.revision, documents.current.revision)
        self.assertEqual(documents.attachments, {"nv_01/body": None, "nv_02/body": None, "nv_02/rfp": "rfp"})

        self.versions[1]["official_revision"] = None
        self.assertIsNone(self.load().current.revision)
        self.versions[1]["version_number"] = 3
        with self.assertRaises(NoticeInputError) as error:
            self.load()
        self.assertEqual(error.exception.code, "NON_CONSECUTIVE_NOTICE_VERSIONS")

    def test_revision_loads_only_the_ready_checklist_from_previous_version(self):
        self.versions[0]["checklist"] = {
            "id": "cl_01", "noticeVersionId": "nv_01", "status": "READY", "items": [],
        }
        self.assertEqual(self.load().previousChecklist.id, "cl_01")

        self.versions[0]["checklist"]["status"] = "FAILED"
        self.assertIsNone(self.load().previousChecklist)

        self.versions[0]["checklist"].update(status="READY", noticeVersionId="nv_02")
        with self.assertRaises(NoticeInputError) as error:
            self.load()
        self.assertEqual(error.exception.code, "INVALID_PREVIOUS_CHECKLIST")

    def test_missing_tampered_and_unsupported_files_have_distinct_errors(self):
        self.versions[1]["attachments"][0]["storage_key"] = "missing"
        with self.assertRaises(NoticeInputError) as error:
            self.load()
        self.assertEqual(error.exception.code, "DOCUMENT_NOT_FOUND")

        self.versions[1]["attachments"][0] = {**self.attachment, "file_name": "첨부.ppt"}
        with self.assertRaises(NoticeInputError) as error:
            self.load()
        self.assertEqual(error.exception.code, "UNSUPPORTED_DOCUMENT_FORMAT")

        self.versions[1]["attachments"][0] = self.attachment
        (self.root / "rfp").write_bytes(b"changed")
        with self.assertRaises(NoticeInputError) as error:
            self.load()
        self.assertEqual(error.exception.code, "DOCUMENT_HASH_MISMATCH")

    def test_rejects_storage_keys_outside_document_root(self):
        outside = self.root.parent / "outside"
        outside.write_bytes(docx_bytes())
        (self.root / "linked").symlink_to(outside)
        for key in ("../outside", str(outside), "linked"):
            with self.subTest(key=key), self.assertRaises(NoticeInputError) as error:
                self.versions[1]["attachments"][0]["storage_key"] = key
                self.load()
            self.assertEqual(error.exception.code, "INVALID_DOCUMENT_STORAGE_KEY")

    def test_empty_and_corrupt_content_yield_parse_errors(self):
        empty = BytesIO()
        Document().save(empty)
        with self.assertRaises(DocumentParseError) as error:
            parse_document(empty.getvalue(), "empty.docx")
        self.assertEqual(error.exception.code, "DOCUMENT_TEXT_UNAVAILABLE")
        with self.assertRaises(DocumentParseError) as error:
            parse_document(b"damaged", "document.docx")
        self.assertEqual(error.exception.code, "DOCUMENT_PARSE_FAILED")

    def test_internal_api_loads_original_files_from_version_ids(self):
        self.write_manifest()
        configuration = {
            "OPENAI_API_KEY": "test-key",
            "BIDPATCH_NOTICE_MANIFEST": str(self.manifest),
            "BIDPATCH_DOCUMENT_ROOT": str(self.root),
        }

        def analyze(documents, *, model_name):
            self.assertEqual(documents.current.documents[0].blocks[0].locator, "2쪽")
            self.assertIn("SFR-009", documents.current.documents[1].blocks[1].text)
            return RevisionResult(
                fromVersionId=documents.fromVersionId,
                toVersionId=documents.toVersionId,
                changes=[],
                checklistItems=[],
                submissionUnits=[],
            )

        app = create_app(job_db=self.root.parent / "jobs.sqlite3", service_token=AUTH["Authorization"].split()[1])
        with (
            patch.dict(os.environ, configuration),
            patch("agent.analysis_service.analyze_revision_documents", side_effect=analyze),
            TestClient(app) as client,
        ):
            accepted = client.post(ANALYSES_PATH, json=self.request.model_dump(), headers=headers("analysis:revision:nv_02:1"))
            self.assertEqual(accepted.status_code, 202)
            result = wait_for_status(client, accepted.headers["Location"], "SUCCEEDED")["result"]
            self.assertEqual(result["toVersionId"], "nv_02")

            self.versions[1]["attachments"][0]["storage_key"] = "missing"
            self.write_manifest()
            accepted = client.post(ANALYSES_PATH, json=self.request.model_dump(), headers=headers("analysis:revision:nv_02:2"))
            failure = wait_for_status(client, accepted.headers["Location"], "FAILED")["failure"]
            self.assertEqual(failure["code"], "DOCUMENT_NOT_FOUND")

    def test_initial_checklist_request_loads_only_its_notice_body_and_attachments(self):
        self.versions[0]["attachments"] = [self.attachment]
        self.versions[1]["body"]["storage_key"] = "other_version_missing"
        self.write_manifest()
        configuration = {
            "OPENAI_API_KEY": "test-key",
            "BIDPATCH_NOTICE_MANIFEST": str(self.manifest),
            "BIDPATCH_DOCUMENT_ROOT": str(self.root),
        }

        def analyze(documents, *, model_name):
            self.assertEqual(documents.noticeVersionId, "nv_01")
            self.assertEqual(documents.attachments, {"nv_01/body": None, "nv_01/rfp": "rfp"})
            self.assertEqual(documents.current.documents[0].blocks[0].text, "Submission deadline")
            self.assertIn("SFR-009", documents.current.documents[1].blocks[1].text)
            return InitialChecklistResult(noticeVersionId="nv_01", checklistItems=[], submissionUnits=[])

        app = create_app(job_db=self.root.parent / "jobs.sqlite3", service_token=AUTH["Authorization"].split()[1])
        with (
            patch.dict(os.environ, configuration),
            patch("agent.analysis_service.analyze_initial_checklist", side_effect=analyze) as executor,
            TestClient(app) as client,
        ):
            request = {"type": "INITIAL_CHECKLIST", "noticeVersionId": "nv_01"}
            accepted = client.post(ANALYSES_PATH, json=request, headers=headers("analysis:initial_checklist:nv_01:1"))
            self.assertEqual(accepted.status_code, 202)
            completed = wait_for_status(client, accepted.headers["Location"], "SUCCEEDED")
            self.assertEqual(completed["result"]["noticeVersionId"], "nv_01")
            executor.assert_called_once()

    def test_initial_checklist_loads_hwpx_mismatched_hwp_and_xlsx_attachments(self):
        from openpyxl import Workbook
        from test_hwp_extraction import _para, _para_text, build_hwp
        from test_hwpx_extraction import build_hwpx

        hwpx_data = build_hwpx(["<hp:p><hp:run><hp:t>HWPX 공고문 본문</hp:t></hp:run></hp:p>"])
        hwp_data = build_hwp([_para(0, _para_text("실제 OLE2 HWP5 제안요청서"))])
        wb = Workbook()
        wb.active.title = "내역"
        wb.active["A1"] = "산출내역서"
        xlsx_buf = BytesIO()
        wb.save(xlsx_buf)
        xlsx_data = xlsx_buf.getvalue()

        self.versions[0]["body"] = self.write_file("hwpx-body", "공고문", hwpx_data)
        self.versions[0]["attachments"] = [
            self.write_file("hwp-att", "제안요청서.hwpx", hwp_data),
            self.write_file("xlsx-att", "산출내역서.xlsx", xlsx_data),
        ]
        self.write_manifest()

        documents = load_initial_checklist_documents(
            InitialChecklistRequest(type="INITIAL_CHECKLIST", noticeVersionId="nv_01"),
            manifest_path=self.manifest,
            document_root=self.root,
        )
        texts = [doc.blocks[0].text for doc in documents.current.documents]
        self.assertEqual(texts, ["HWPX 공고문 본문", "실제 OLE2 HWP5 제안요청서", "산출내역서"])
        self.assertEqual(documents.current.documents[0].name, "공고문.hwpx")
