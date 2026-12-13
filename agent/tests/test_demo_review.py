import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient

from agent.api import ANALYSES_PATH
from agent.demo_review import create_demo_app
from test_api import AUTH, headers, wait_for_status


class DemoReviewTests(unittest.TestCase):
    def test_seeded_review_reads_docx_and_preserves_unreadable_file_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            file_name = "example-proof.docx"
            unreadable = "unreadable-proof.docx"
            proof = "유사 사업 수행 실적 추가 1건 (예시)"
            document = Document()
            document.add_paragraph("BidPatch UI 데모용 가상 파일")
            document.add_paragraph(proof)
            document.save(root / file_name)
            (root / unreadable).write_bytes(b"corrupt")

            evidence = {
                "noticeVersionId": "10",
                "attachmentId": None,
                "location": "3쪽",
                "excerpt": "유사 사업 수행 실적 2건 이상에 대한 실적증명서를 제출해야 합니다.",
            }
            checklist = {
                "id": "11",
                "noticeVersionId": "10",
                "status": "READY",
                "items": [{
                    "id": "12",
                    "title": "유사 사업 실적증명서",
                    "applicability": None,
                    "requiredDocuments": ["실적증명서"],
                    "criteria": "유사 사업 수행 실적 2건 이상",
                    "dueAt": None,
                    "submissionMethod": None,
                    "evidence": [evidence],
                    "position": 1,
                    "previousItemId": None,
                }],
            }
            manifest = root / "reviews.json"
            manifest.write_text(json.dumps({"reviews": [
                {
                    "id": review_id,
                    "checklist": checklist,
                    "documents": [{"id": document_id, "file_name": name, "storage_key": name}],
                }
                for review_id, document_id, name in (("21", "31", file_name), ("22", "32", unreadable))
            ]}), encoding="utf-8")
            env = {
                "BIDPATCH_REVIEW_MANIFEST": str(manifest),
                "BIDPATCH_DOCUMENT_ROOT": str(root),
                "BIDPATCH_AGENT_JOB_DB": str(root / "jobs.sqlite3"),
                "BIDPATCH_AGENT_SERVICE_TOKEN": AUTH["Authorization"].split()[1],
            }

            with patch.dict(os.environ, env, clear=True), TestClient(create_demo_app()) as client:
                good_request = {"type": "DOCUMENT_REVIEW", "reviewId": "21"}
                self.assertEqual(client.post(ANALYSES_PATH, json=good_request).status_code, 401)
                self.assertEqual(client.post("/analyze", json={}).status_code, 404)

                good = client.post(ANALYSES_PATH, json=good_request, headers=headers("review-good"))
                self.assertEqual(good.status_code, 202)
                result = wait_for_status(client, good.headers["Location"], "SUCCEEDED")["result"]
                self.assertEqual(result["reviewId"], "21")
                finding = result["items"][0]
                self.assertEqual(finding["checklistItemId"], "12")
                self.assertEqual(finding["status"], "NEEDS_UPDATE")
                self.assertEqual(finding["noticeEvidence"], [evidence])
                self.assertEqual(finding["documentEvidence"], [{
                    "documentId": "31",
                    "location": "본문 문단 2",
                    "excerpt": proof,
                }])

                bad = client.post(
                    ANALYSES_PATH,
                    json={"type": "DOCUMENT_REVIEW", "reviewId": "22"},
                    headers=headers("review-bad"),
                )
                self.assertEqual(bad.status_code, 202)
                failed = wait_for_status(client, bad.headers["Location"], "FAILED")
                self.assertIsNone(failed["result"])
                self.assertEqual(failed["failure"]["code"], "DOCUMENT_PARSE_FAILED")
                self.assertIn(unreadable, failed["failure"]["detail"])
                self.assertIn("다시 업로드", failed["failure"]["detail"])
