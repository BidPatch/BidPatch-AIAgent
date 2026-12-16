import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import DEFAULT, Mock, patch, sentinel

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
from agent.database_input import DatabaseInputError
from agent.tests.test_api import headers, wait_for_status


class MySqlAnalysisApiTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "BIDPATCH_INPUT_SOURCE": "mysql",
            "BIDPATCH_NOTICE_MANIFEST": "/unused/notice-manifest.json",
            "BIDPATCH_REVIEW_MANIFEST": "/unused/review-manifest.json",
            "BIDPATCH_REVISION_FIXTURE": "/unused/revision-fixture.json",
            "OPENAI_API_KEY": "not-used-by-test",
            "BIDPATCH_MODEL": "mysql-api-test-model",
        }))
        self.source = Mock(spec=["load_initial_checklist", "load_revision", "load_review"])
        self.enterContext(patch("agent.analysis_service.configured_mysql_source", return_value=self.source))
        self.analyzers = self.enterContext(patch.multiple(
            "agent.analysis_service",
            analyze_initial_checklist=DEFAULT,
            analyze_revision_documents=DEFAULT,
            analyze_document_review=DEFAULT,
        ))
        self.client = self.enterContext(TestClient(create_app(
            job_db=Path(directory) / "jobs.sqlite3", service_token="test-service-token",
        )))

    def submit(self, request, *, status="SUCCEEDED"):
        response = self.client.post(
            ANALYSES_PATH,
            json=request.model_dump(mode="json"),
            headers=headers(f"mysql:{request.type}"),
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "QUEUED")
        return wait_for_status(self.client, response.headers["Location"], status)

    def test_mysql_mode_resolves_ids_for_each_analysis_even_if_manifest_options_are_set(self):
        examples = (
            (
                InitialChecklistRequest(type="INITIAL_CHECKLIST", noticeVersionId="11"),
                self.source.load_initial_checklist,
                sentinel.initial_documents,
                self.analyzers["analyze_initial_checklist"],
                InitialChecklistResult(noticeVersionId="11", checklistItems=[], submissionUnits=[]),
            ),
            (
                RevisionRequest(type="REVISION", fromVersionId="11", toVersionId="12"),
                self.source.load_revision,
                sentinel.revision_documents,
                self.analyzers["analyze_revision_documents"],
                RevisionResult(fromVersionId="11", toVersionId="12", changes=[], checklistItems=[], submissionUnits=[]),
            ),
            (
                DocumentReviewRequest(type="DOCUMENT_REVIEW", reviewId="42"),
                self.source.load_review,
                sentinel.review_input,
                self.analyzers["analyze_document_review"],
                DocumentReviewResult(reviewId="42", items=[]),
            ),
        )

        for request, load_input, input_data, analyze, expected in examples:
            with self.subTest(analysis_type=request.type):
                load_input.return_value = input_data
                analyze.return_value = expected
                result = self.submit(request)
                load_input.assert_called_once_with(request)
                analyze.assert_called_once_with(input_data, model_name="mysql-api-test-model")
                self.assertEqual(result["type"], request.type)
                self.assertEqual(result["result"], expected.model_dump(mode="json"))
                self.assertIsNone(result["failure"])

    def test_mysql_mode_preserves_retryable_input_failure_without_calling_the_model(self):
        self.source.load_review.side_effect = DatabaseInputError(
            "INPUT_DB_UNAVAILABLE", "읽기 전용 DB에 연결할 수 없습니다.", retryable=True,
        )
        result = self.submit(DocumentReviewRequest(type="DOCUMENT_REVIEW", reviewId="42"), status="FAILED")

        self.assertEqual(result["failure"], {
            "code": "INPUT_DB_UNAVAILABLE",
            "detail": "읽기 전용 DB에 연결할 수 없습니다.",
            "retryable": True,
        })
        self.assertIsNone(result["result"])
        self.analyzers["analyze_document_review"].assert_not_called()
