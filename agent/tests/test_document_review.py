import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient

from agent.api import ANALYSES_PATH, create_app
from agent.contracts import DocumentReviewResult
from agent.evidence import ReviewDraft
from agent.review import ReviewReader, _validate_result
from agent.review_loader import ReviewInputError, ReviewSource, load_pinned_review
from test_api import AUTH, headers, wait_for_status


NOTICE_EVIDENCE = {
    "noticeVersionId": "nv_02",
    "attachmentId": "att_requirements",
    "location": "3쪽",
    "excerpt": "유사 사업 실적증명서 2건을 제출해야 합니다.",
}


class DocumentReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.documents = self.directory / "documents"
        self.documents.mkdir()
        self.manifest = self.directory / "review-manifest.json"

        checklist_item = {
            "id": "cli_proof",
            "title": "유사 사업 실적증명서",
            "applicability": None,
            "requiredDocuments": ["실적증명서"],
            "criteria": "유사 사업 실적 2건",
            "dueAt": None,
            "submissionMethod": None,
            "evidence": [NOTICE_EVIDENCE],
            "position": 1,
            "previousItemId": None,
        }
        self.checklist = {
            "id": "cl_demo",
            "noticeVersionId": "nv_02",
            "status": "READY",
            "items": [checklist_item],
        }
        self.reviews = [
            {
                "id": f"rev_{count}",
                "checklist": self.checklist,
                "documents": [self._write_proof(count)],
            }
            for count in (1, 2)
        ]

    def _write_proof(self, count):
        file_name = f"proof-{count}.docx"
        document = Document()
        document.add_paragraph(f"유사 사업 수행 실적 {count}건")
        document.save(self.documents / file_name)
        return {"id": f"doc_{count}", "file_name": file_name, "storage_key": file_name}

    def _validate_finding(self, status, *, action=None, read_limit=None, excerpt=None):
        inputs = load_pinned_review(ReviewSource.model_validate(self.reviews[0]), self.documents)
        reader = ReviewReader(inputs)
        (item,) = reader.list_checklist_items()
        evidence = []
        for doc in reader.list_documents()[:read_limit]:
            (block,) = reader.read_document(doc["document_id"])["blocks"]
            evidence.append({"documentId": doc["document_id"], "location": block["locator"],
                             "excerpt": excerpt or block["text"]})
        result = DocumentReviewResult.model_validate({
            "reviewId": "rev_1",
            "items": [{"checklistItemId": item["id"], "status": status, "reason": "모델의 검토 결과",
                       "nextAction": action, "noticeEvidence": [],
                       "documentEvidence": evidence}],
        })
        return _validate_result(result, inputs, reader).items[0]

    def test_two_separately_identified_projects_in_one_file_can_satisfy_a_count(self):
        doc = Document()
        doc.add_paragraph("유사 사업 수행 실적 목록 | 청사 전산망 구축 | 시청 정보화 사업")
        doc.save(self.documents / "proof-1.docx")
        finding = self._validate_finding("SATISFIED")
        self.assertEqual(finding.status, "SATISFIED")
        self.assertEqual(finding.reason, "모델의 검토 결과")
        self.assertIsNone(finding.nextAction)

    def test_model_can_cite_evidence_across_multiple_files(self):
        second = Document()
        second.add_paragraph("별도 사업 실적 1건")
        second.save(self.documents / "proof-2.docx")
        self.reviews[0]["documents"].extend(self.reviews[1]["documents"])
        finding = self._validate_finding("SATISFIED")
        self.assertEqual(finding.status, "SATISFIED")
        self.assertEqual([ref.documentId for ref in finding.documentEvidence], ["doc_1", "doc_2"])

    def test_review_still_requires_exactly_one_finding_per_checklist_id(self):
        inputs = load_pinned_review(ReviewSource.model_validate(self.reviews[0]), self.documents)
        reader = ReviewReader(inputs)
        reader.list_checklist_items()
        reader.read_document("doc_1")
        finding = self._validate_finding("NEEDS_CONFIRMATION")
        other_id = finding.model_copy(update={"checklistItemId": "other"})
        for items in ([], [finding, finding], [other_id]):
            with self.subTest(items=items), self.assertRaisesRegex(ValueError, "각 항목을 한 번씩"):
                _validate_result(DocumentReviewResult(reviewId="rev_1", items=items), inputs, reader)

    def test_needs_update_cannot_skip_other_files_or_the_next_action(self):
        self.reviews[0]["documents"].extend(self.reviews[1]["documents"])
        with self.assertRaisesRegex(ValueError, "모든 원문"):
            self._validate_finding("NEEDS_UPDATE", read_limit=1, action="실적 추가")
        for status in ("MISSING", "NEEDS_UPDATE"):
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, "후속 조치"):
                self._validate_finding(status, action="  ")
        self.assertEqual(self._validate_finding("NEEDS_CONFIRMATION", read_limit=1).status, "NEEDS_CONFIRMATION")

    def test_explicit_version_or_deadline_conflict_requires_confirmation(self):
        for criterion, text, due in (
            ("KWCAG 2.2 준수", "KWCAG 2.1 준수", None),
            ("접근성 지침(KWCAG) 2.2 준수", "접근성 지침(KWCAG) 2.1 기준에 따라 개발", None),
            ("제안서 기한 준수", "제안서 제출 마감 2026.12.15 17:00", "2026-12-16T08:00:00Z"),
        ):
            with self.subTest(text=text):
                self.checklist["items"][0].update({"title": "제안서", "criteria": criterion, "dueAt": due,
                                                   "requiredDocuments": ["제안서"]})
                doc = Document()
                doc.add_paragraph(text)
                doc.save(self.documents / "proof-1.docx")
                self.assertEqual(self._validate_finding("SATISFIED").status, "NEEDS_CONFIRMATION")
        self.checklist["items"][0]["dueAt"] = "2026-12-15T08:00:00Z"
        self.assertEqual(self._validate_finding("SATISFIED").status, "SATISFIED")

    def test_preserves_grounded_model_judgment_without_matching_free_repair_keywords(self):
        self.checklist["items"][0].update({
            "title": "하자보수", "criteria": "미준수 항목 무상 시정", "requiredDocuments": [],
            "evidence": [{**NOTICE_EVIDENCE, "excerpt": "미준수 항목을 무상으로 시정한다."}],
        })
        for text, status, action in (
            ("추가 대가 없이 미준수 항목을 보완합니다.", "SATISFIED", None),
            ("무상 시정 불가", "NEEDS_UPDATE", "시정 비용 부담 조건을 수정하세요."),
            ("조건은 추후 협의합니다.", "NEEDS_CONFIRMATION", "시정 비용을 확인하세요."),
        ):
            with self.subTest(status=status):
                doc = Document()
                doc.add_paragraph(text)
                doc.save(self.documents / "proof-1.docx")
                finding = self._validate_finding(status, action=action)
                self.assertEqual((finding.status, finding.reason, finding.nextAction),
                                 (status, "모델의 검토 결과", action))
                self.assertEqual(finding.documentEvidence[0].excerpt, text)

    def test_joint_bid_exception_needs_a_real_document_quote(self):
        self.checklist["items"][0].update({
            "title": "공동수급협정서", "applicability": "공동수급으로 참여하는 경우",
            "requiredDocuments": ["공동수급협정서"], "criteria": "공동수급협정서 제출",
        })
        doc = Document()
        doc.add_paragraph("당사는 다른 업체와 공동으로 참여합니다.")
        doc.save(self.documents / "proof-1.docx")
        with self.assertRaisesRegex(ValueError, "원문과 일치하지 않는"):
            self._validate_finding("SATISFIED", excerpt="단독 입찰")

    def test_review_needs_a_checklist_with_pinned_evidence(self):
        item = self.checklist["items"][0]
        foreign = {**NOTICE_EVIDENCE, "noticeVersionId": "nv_01"}
        for items in ([], [{**item, "evidence": []}], [{**item, "evidence": [foreign]}],
                      [{**item, "evidence": [NOTICE_EVIDENCE, foreign]}]):
            self.checklist["items"] = items
            with self.subTest(items=items), self.assertRaises(ReviewInputError):
                self._validate_finding("SATISFIED")
        self.checklist["items"] = [{**item, "evidence": [foreign], "previousItemId": "old"}]
        with self.assertRaises(ReviewInputError):
            self._validate_finding("NEEDS_CONFIRMATION")
        history = {"versions": [
            {"id": f"nv_0{i}", "notice_number": "notice", "version_number": i, "official_revision": None,
             "body": {"id": "body", "file_name": "body.docx", "storage_key": "body"}, "attachments": []}
            for i in (1, 2)
        ]}
        self.reviews[0]["history"] = history
        history["versions"][0]["checklist"] = {
            "id": "previous", "noticeVersionId": "nv_01", "status": "READY",
            "items": [{**item, "id": "old", "evidence": [foreign]}],
        }
        self.assertEqual(self._validate_finding("NEEDS_CONFIRMATION").noticeEvidence[0].noticeVersionId, "nv_01")
        history["versions"][0]["notice_number"] = "unrelated"
        with self.assertRaises(ReviewInputError):
            self._validate_finding("NEEDS_CONFIRMATION")

    @contextmanager
    def _client(self, make_agent):
        self.manifest.write_text(json.dumps({"reviews": self.reviews}, ensure_ascii=False), encoding="utf-8")
        configuration = {
            "OPENAI_API_KEY": "test-key",
            "BIDPATCH_REVIEW_MANIFEST": str(self.manifest),
            "BIDPATCH_DOCUMENT_ROOT": str(self.documents),
        }
        app = create_app(job_db=self.directory / "jobs.sqlite3", service_token=AUTH["Authorization"].split()[1])
        with (
            patch.dict(os.environ, configuration),
            patch("deepagents.create_deep_agent", side_effect=make_agent) as create_agent,
            patch("deepagents.register_harness_profile"),
            patch("langchain_openai.ChatOpenAI"),
            patch("agent.evidence.request_repair", side_effect=ValueError("수정 불가")),
            TestClient(app) as client,
        ):
            yield client, create_agent

    def _submit(self, client, review_id, *, attempt=1):
        accepted = client.post(
            ANALYSES_PATH,
            json={"type": "DOCUMENT_REVIEW", "reviewId": review_id},
            headers=headers(f"analysis:document_review:{review_id}:{attempt}"),
        )
        self.assertEqual(accepted.status_code, 202)
        self.assertEqual(accepted.json()["status"], "QUEUED")
        return accepted

    def _agent(self, evidence_changes=None):
        def make_agent(**options):
            self.assertIs(options["response_format"], ReviewDraft)
            tools = {tool.__name__: tool for tool in options["tools"]}

            def invoke(_):
                (checklist_item,) = tools["list_checklist_items"]()
                (document,) = tools["list_documents"]()
                document_id = document["document_id"]
                source = tools["read_document"](document_id)
                (block,) = source["blocks"]
                count = int(document_id.split("_")[1])
                self.assertEqual(block["text"], f"유사 사업 수행 실적 {count}건")
                document_evidence = {
                    "blockId": block["blockId"],
                    "excerpt": block["text"],
                }
                document_evidence.update(evidence_changes or {})
                return {"structured_response": {
                    "reviewId": f"rev_{count}",
                    "items": [{
                        "checklistItemId": checklist_item["id"],
                        "status": "SATISFIED" if count == 2 else "NEEDS_UPDATE",
                        "reason": f"지정된 파일에서 실적증명서 {count}건을 확인했습니다.",
                        "nextAction": None if count == 2 else "실적증명서 1건을 더 올려 주세요.",
                        "documentEvidence": [document_evidence],
                    }],
                }}

            return SimpleNamespace(invoke=invoke)

        return make_agent

    def test_reviews_read_their_fixed_upload_and_return_grounded_results(self):
        with self._client(self._agent()) as (client, create_agent):
            for count, expected in ((1, "NEEDS_UPDATE"), (2, "SATISFIED")):
                with self.subTest(review_id=f"rev_{count}"):
                    accepted = self._submit(client, f"rev_{count}")
                    job = wait_for_status(client, accepted.headers["Location"], "SUCCEEDED")
                    self.assertEqual(job["type"], "DOCUMENT_REVIEW")
                    self.assertIsNone(job["failure"])
                    self.assertEqual(job["result"]["reviewId"], f"rev_{count}")
                    (item,) = job["result"]["items"]
                    self.assertEqual(item["checklistItemId"], "cli_proof")
                    self.assertEqual(item["status"], expected)
                    self.assertEqual(item["noticeEvidence"], [NOTICE_EVIDENCE])
                    self.assertEqual(item["documentEvidence"], [{
                        "documentId": f"doc_{count}",
                        "location": "본문 문단 1",
                        "excerpt": f"유사 사업 수행 실적 {count}건",
                    }])
                    replay = self._submit(client, f"rev_{count}")
                    self.assertEqual(replay.json()["analysisId"], accepted.json()["analysisId"])
            self.assertEqual(create_agent.call_count, 2)

    def test_missing_deadline_is_not_a_blanket_hold_on_content_review(self):
        # A saved checklist may include an older scheduling note in its criteria.
        # Script the model replies to verify the submitted prompt and downstream handling.
        doc = Document()
        promise = "웹 접근성 미준수 항목을 하자보수 기간 내에 시정합니다."
        doc.add_paragraph(promise)
        doc.save(self.documents / "proof-1.docx")
        template = self.checklist["items"][0]
        rows = [
            ("plan", "시정 계획", "시정 계획을 명시해야 한다. 기술제안서 제출 마감일시는 별도 확인이 필요하다.",
             "시정 계획을 명시해야 한다.", "SATISFIED", None),
            ("cost", "무상 시정", "무상 시정 계획을 명시해야 한다.",
             "무상 시정 계획을 명시해야 한다.", "NEEDS_UPDATE", "비용 부담을 명시하세요."),
            ("period", "유효기간", "제안서가 제출 마감일에 유효해야 한다.",
             "제안서가 제출 마감일에 유효해야 한다.", "NEEDS_CONFIRMATION", "마감일과 유효기간을 확인하세요."),
        ]
        self.checklist["items"] = [
            {**template, "id": key, "title": title, "criteria": criteria, "position": index,
             "requiredDocuments": ["기술제안서"], "evidence": [{**NOTICE_EVIDENCE, "excerpt": excerpt}]}
            for index, (key, title, criteria, excerpt, _, _) in enumerate(rows, 1)
        ]

        def make_agent(**options):
            prompt = options["system_prompt"]
            self.assertNotIn("기한이 불명확하면 NEEDS_CONFIRMATION", prompt)
            self.assertIn("일정이 이 요건의 충족 여부와 무관하면", prompt)
            self.assertIn("시점이 판정에 꼭 필요한데", prompt)
            self.assertNotIn("기한만 시간대를 포함하는 ISO 8601", prompt)
            tools = {tool.__name__: tool for tool in options["tools"]}

            def invoke(_):
                items = tools["list_checklist_items"]()
                self.assertTrue(all(item["dueAt"] is None for item in items))
                self.assertEqual(items[0]["criteria"], rows[0][2])
                (document,) = tools["list_documents"]()
                (block,) = tools["read_document"](document["document_id"])["blocks"]
                self.assertEqual(block["text"], promise)
                return {"structured_response": {"reviewId": "rev_1", "items": [
                    {"checklistItemId": key, "status": status, "nextAction": action,
                     "reason": action or "시정 계획이 명시되어 있습니다.",
                     "documentEvidence": [{"blockId": block["blockId"], "excerpt": promise}]}
                    for key, _, _, _, status, action in rows
                ]}}

            return SimpleNamespace(invoke=invoke)

        with self._client(make_agent) as (client, _):
            accepted = self._submit(client, "rev_1")
            job = wait_for_status(client, accepted.headers["Location"], "SUCCEEDED")
            self.assertEqual([(i["checklistItemId"], i["status"], i["nextAction"]) for i in job["result"]["items"]],
                             [(key, status, action) for key, _, _, _, status, action in rows])

    def test_confirmed_inapplicable_requirement_is_satisfied_with_document_evidence(self):
        proof = Document()
        proof.add_paragraph("본 사업은 단독 입찰로 참여합니다.")
        proof.save(self.documents / "proof-1.docx")
        agreement_evidence = {
            **NOTICE_EVIDENCE,
            "excerpt": "공동수급으로 참여하는 입찰자는 공동수급협정서를 제출해야 합니다.",
        }
        self.checklist["items"][0].update({
            "id": "cli_agreement",
            "title": "공동수급협정서",
            "applicability": "공동수급으로 참여하는 입찰자",
            "requiredDocuments": ["공동수급협정서"],
            "criteria": "공동수급으로 참여하면 공동수급협정서 제출",
            "evidence": [agreement_evidence],
        })

        def make_agent(**options):
            self.assertRegex(options["system_prompt"], r"적용되지[^\n]*SATISFIED")
            tools = {tool.__name__: tool for tool in options["tools"]}

            def invoke(_):
                (checklist_item,) = tools["list_checklist_items"]()
                self.assertEqual(checklist_item["applicability"], "공동수급으로 참여하는 입찰자")
                (document,) = tools["list_documents"]()
                (block,) = tools["read_document"](document["document_id"])["blocks"]
                self.assertIn("단독 입찰", block["text"])
                return {"structured_response": {
                    "reviewId": "rev_1",
                    "items": [{
                        "checklistItemId": checklist_item["id"],
                        "status": "SATISFIED",
                        "reason": "단독 입찰로 참여하므로 공동수급협정서 제출 대상이 아닙니다.",
                        "nextAction": None,
                        "documentEvidence": [{
                            "blockId": block["blockId"],
                            "excerpt": "단독 입찰",
                        }],
                    }],
                }}

            return SimpleNamespace(invoke=invoke)

        with self._client(make_agent) as (client, _):
            accepted = self._submit(client, "rev_1")
            job = wait_for_status(client, accepted.headers["Location"], "SUCCEEDED")
            (finding,) = job["result"]["items"]
            self.assertEqual(finding["status"], "SATISFIED")
            self.assertIn("제출 대상이 아닙니다", finding["reason"])
            self.assertIsNone(finding["nextAction"])
            self.assertEqual(finding["noticeEvidence"], [agreement_evidence])
            self.assertEqual(finding["documentEvidence"], [{
                "documentId": "doc_1",
                "location": "본문 문단 1",
                "excerpt": "단독 입찰",
            }])

    def test_rejects_invented_excerpts_and_other_reviews_documents(self):
        for attempt, evidence_changes in enumerate((
            {"excerpt": "유사 사업 수행 실적 999건"},
            {"documentId": "doc_2"},
            {"blockId": "unknown-block"},
        ), start=1):
            with self.subTest(evidence_changes=evidence_changes), self._client(self._agent(evidence_changes)) as (client, _):
                accepted = self._submit(client, "rev_1", attempt=attempt)
                job = wait_for_status(client, accepted.headers["Location"], "FAILED")
                self.assertIsNone(job["result"])
                self.assertIsNotNone(job["failure"])

    def test_missing_snapshot_file_fails_before_model_is_called(self):
        (self.documents / "proof-1.docx").unlink()
        with self._client(self._agent()) as (client, create_agent):
            accepted = self._submit(client, "rev_1")
            job = wait_for_status(client, accepted.headers["Location"], "FAILED")
            self.assertIsNone(job["result"])
            self.assertEqual(job["failure"]["code"], "DOCUMENT_NOT_FOUND")
            create_agent.assert_not_called()

    def test_unreadable_document_fails_the_whole_review_and_names_the_file(self):
        file_name = "첨부실적증명서.ppt"
        (self.documents / file_name).write_bytes(b"unsupported document")
        self.reviews[0]["documents"].append({
            "id": "doc_unsupported",
            "file_name": file_name,
            "storage_key": file_name,
        })

        with self._client(self._agent()) as (client, create_agent):
            accepted = self._submit(client, "rev_1")
            job = wait_for_status(client, accepted.headers["Location"], "FAILED")
            self.assertIsNone(job["result"])
            self.assertEqual(job["failure"]["code"], "UNSUPPORTED_DOCUMENT_FORMAT")
            self.assertIn(file_name, job["failure"]["detail"])
            self.assertIn("다시 업로드", job["failure"]["detail"])
            create_agent.assert_not_called()

    def test_rejects_missing_judgment_when_a_pinned_document_was_not_read(self):
        self.reviews[0]["documents"].extend(self.reviews[1]["documents"])

        def make_agent(**options):
            tools = {tool.__name__: tool for tool in options["tools"]}

            def invoke(_):
                (checklist_item,) = tools["list_checklist_items"]()
                first, _second = tools["list_documents"]()
                tools["read_document"](first["document_id"])
                return {"structured_response": {
                    "reviewId": "rev_1",
                    "items": [{
                        "checklistItemId": checklist_item["id"],
                        "status": "MISSING",
                        "reason": "실적증명서를 확인할 수 없습니다.",
                        "nextAction": "실적증명서를 확인해 주세요.",
                        "documentEvidence": [],
                    }],
                }}

            return SimpleNamespace(invoke=invoke)

        with self._client(make_agent) as (client, create_agent):
            accepted = self._submit(client, "rev_1")
            job = wait_for_status(client, accepted.headers["Location"], "FAILED")
            self.assertIsNone(job["result"])
            self.assertEqual(job["failure"]["code"], "ANALYSIS_FAILED")
            create_agent.assert_called_once()
