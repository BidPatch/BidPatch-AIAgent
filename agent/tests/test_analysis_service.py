import os
import unittest
from unittest.mock import Mock, patch

from openai import APIConnectionError

from agent.analysis_service import execute_job
from agent.contracts import AnalysisFailure, DocumentReviewRequest, DocumentReviewResult, RevisionResult
from agent.notice_loader import NoticeInputError


REVIEW = {"type": "DOCUMENT_REVIEW", "reviewId": "r1"}
REVISION = {"type": "REVISION", "fromVersionId": "v1", "toVersionId": "v2"}


class AnalysisServiceTests(unittest.TestCase):
    def test_runner_receives_a_validated_request_and_returns_a_serializable_result(self):
        runner = Mock(return_value=DocumentReviewResult(reviewId="r1", items=[]))
        result = execute_job("job-1", REVIEW, run_job=runner)

        runner.assert_called_once_with(DocumentReviewRequest(**REVIEW))
        self.assertEqual(result, {"reviewId": "r1", "items": []})

    def test_incomplete_stored_request_never_reaches_the_runner(self):
        runner = Mock()
        result = execute_job("job-1", {"type": "REVISION", "toVersionId": "v2"}, run_job=runner)

        runner.assert_not_called()
        self.assertIsInstance(result, AnalysisFailure)
        self.assertEqual(result.code, "ANALYSIS_FAILED")
        self.assertFalse(result.retryable)

    def test_results_from_another_review_or_version_cannot_be_persisted_as_success(self):
        other_review = DocumentReviewResult(reviewId="r2", items=[])
        other_version = RevisionResult(
            fromVersionId="v0", toVersionId="v2", changes=[], checklistItems=[], submissionUnits=[],
        )
        for payload, value in ((REVIEW, other_review), (REVISION, other_version), (REVIEW, other_version)):
            with self.subTest(payload=payload, result=value):
                result = execute_job("job-1", payload, run_job=Mock(return_value=value))
                self.assertIsInstance(result, AnalysisFailure)
                self.assertEqual(result.code, "ANALYSIS_FAILED")
                self.assertFalse(result.retryable)

    def test_failed_notice_load_does_not_fall_back_to_the_revision_fixture(self):
        environment = {
            "BIDPATCH_INPUT_SOURCE": "manifest",
            "BIDPATCH_NOTICE_MANIFEST": "missing.json",
            "BIDPATCH_REVISION_FIXTURE": "example.json",
            "OPENAI_API_KEY": "offline",
        }
        error = NoticeInputError("NOTICE_MANIFEST_NOT_FOUND", "공고 목록을 찾을 수 없습니다.")
        with (
            patch.dict(os.environ, environment),
            patch("agent.analysis_service.load_revision_documents", side_effect=error),
            patch("agent.analysis_service.analyze_revision") as fixture_runner,
        ):
            result = execute_job("job-1", REVISION)

        fixture_runner.assert_not_called()
        self.assertEqual(result, AnalysisFailure(code=error.code, detail=str(error), retryable=False))

    def test_model_connection_and_result_errors_have_different_retry_policies(self):
        for error, code, retryable in (
            (APIConnectionError(message="private details", request=Mock(headers={})), "MODEL_UNAVAILABLE", True),
            (ValueError("private details"), "ANALYSIS_FAILED", False),
        ):
            with self.subTest(error=type(error)):
                result = execute_job("job-1", REVIEW, run_job=Mock(side_effect=error))
                self.assertIsInstance(result, AnalysisFailure)
                self.assertEqual(result.code, code)
                self.assertEqual(result.retryable, retryable)
                self.assertNotIn("private details", result.detail)
