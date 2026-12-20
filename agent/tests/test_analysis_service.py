import os
import unittest
from unittest.mock import Mock, patch

from openai import APIConnectionError, OpenAIError

from agent.analysis_service import execute_job
from agent.contracts import AnalysisFailure, DocumentReviewRequest, DocumentReviewResult, RevisionResult
from agent.notice_loader import NoticeInputError
from agent.notice_result_validation import NoticeCoverageError


REVIEW = {"type": "DOCUMENT_REVIEW", "reviewId": "r1"}
REVISION = {"type": "REVISION", "fromVersionId": "v1", "toVersionId": "v2"}


class AnalysisServiceTests(unittest.TestCase):
    def test_runner_receives_a_validated_request_and_returns_a_serializable_result(self):
        runner = Mock(return_value=DocumentReviewResult(reviewId="r1", items=[]))
        with self.assertNoLogs("agent.analysis_service", level="WARNING"):
            result = execute_job("job-1", REVIEW, run_job=runner)

        runner.assert_called_once_with(DocumentReviewRequest(**REVIEW))
        self.assertEqual(result, {"reviewId": "r1", "items": []})

    def test_incomplete_stored_request_never_reaches_the_runner(self):
        runner = Mock()
        with self.assertLogs("agent.analysis_service", level="WARNING") as logs:
            result = execute_job("job-1", {"type": "REVISION", "toVersionId": "v2"}, run_job=runner)

        self.assertIn("type=REVISION category=validation exception=ValidationError", logs.output[0])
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
                with self.assertLogs("agent.analysis_service", level="WARNING"):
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
            self.assertLogs("agent.analysis_service", level="WARNING") as logs,
        ):
            result = execute_job("job-1", REVISION)

        fixture_runner.assert_not_called()
        self.assertIn("category=job_input", logs.output[0])
        self.assertEqual(result, AnalysisFailure(code=error.code, detail=str(error), retryable=False))

    def test_model_connection_and_result_errors_have_different_retry_policies(self):
        for error, category, code, retryable in (
            (APIConnectionError(message="private details", request=Mock(headers={})),
             "model_unavailable", "MODEL_UNAVAILABLE", True),
            (OpenAIError("private details"), "model_error", "ANALYSIS_FAILED", False),
            (ValueError("private details"), "validation", "ANALYSIS_FAILED", False),
            (NoticeCoverageError("마감일 누락"), "notice_coverage", "ANALYSIS_FAILED", False),
            (RuntimeError("private details"), "unexpected", "ANALYSIS_FAILED", False),
        ):
            with self.subTest(error=type(error)):
                with self.assertLogs("agent.analysis_service", level="WARNING") as logs:
                    result = execute_job("job-1", REVIEW, run_job=Mock(side_effect=error))
                self.assertEqual(len(logs.records), 1)
                self.assertEqual(logs.records[0].getMessage(), (
                    f"analysis_failed analysis_id=job-1 type=DOCUMENT_REVIEW "
                    f"category={category} exception={type(error).__name__}"
                    + {"notice_coverage": " reasonCode=NOTICE_COVERAGE",
                       "validation": " reasonCode=VALIDATION_FAILED"}.get(category, "")
                ))
                self.assertIsNone(logs.records[0].exc_info)
                self.assertIsInstance(result, AnalysisFailure)
                self.assertEqual(result.code, code)
                self.assertEqual(result.retryable, retryable)
                self.assertNotIn("private details", result.detail)
                if isinstance(error, NoticeCoverageError):
                    self.assertNotIn(str(error), result.detail)

    def test_malformed_request_never_logs_raw_fields_or_pydantic_inputs(self):
        for kind in ("private details", ["private details"]):
            with self.subTest(kind=kind):
                with self.assertLogs("agent.analysis_service", level="WARNING") as logs:
                    result = execute_job("job-1", {"type": kind, "reviewId": "private details"})
                self.assertIsInstance(result, AnalysisFailure)
                self.assertIn("type=UNKNOWN category=validation exception=ValidationError", logs.output[0])
                self.assertNotIn("private details", logs.output[0])
