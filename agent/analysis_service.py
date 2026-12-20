"""Resolve analysis inputs, run the appropriate analyzer and validate its result."""

import logging
import os
from collections.abc import Callable
from typing import Any

from openai import APIConnectionError, InternalServerError, OpenAIError, RateLimitError
from pydantic import TypeAdapter

from .analysis import DEFAULT_MODEL
from .contracts import (
    RESULT_MODELS,
    AnalysisFailure,
    AnalysisJobRequest,
    AnalysisJobResult,
    DocumentReviewRequest,
    InitialChecklistRequest,
    RevisionRequest,
)
from .database_input import DatabaseInputError, configured_mysql_source
from .evidence import analysis_id as evidence_analysis_id
from .initial_checklist import analyze_initial_checklist
from .notice_loader import NoticeInputError, load_initial_checklist_documents, load_revision_documents
from .review import analyze_document_review
from .review_loader import ReviewInputError, load_review_input
from .revision import RevisionInputError, analyze_revision, analyze_revision_documents
from .trace_callbacks import record, validating
from .tracing import current_trace
from .validation import NoticeCoverageError, ValidationIssue, diagnostics, public_detail
from .validation_capture import capture_job, capture_response


AnalysisRunner = Callable[[AnalysisJobRequest], AnalysisJobResult]
request_adapter = TypeAdapter(AnalysisJobRequest)
logger = logging.getLogger(__name__)


class AnalysisJobError(Exception):
    def __init__(self, code: str, detail: str, *, retryable: bool = False) -> None:
        super().__init__(detail)
        self.failure = AnalysisFailure(code=code, detail=detail, retryable=retryable)


def configured_model() -> str:
    if not os.environ.get("OPENAI_API_KEY"):
        raise AnalysisJobError("MODEL_NOT_CONFIGURED", "분석 서비스의 OpenAI API 키를 설정해 주세요.")
    return os.environ.get("BIDPATCH_MODEL", DEFAULT_MODEL)


def run_local_analysis(request: AnalysisJobRequest) -> AnalysisJobResult:
    """Resolve IDs from exactly one configured source, without falling back on errors."""
    input_source = os.environ.get("BIDPATCH_INPUT_SOURCE", "manifest")
    try:
        if input_source == "mysql":
            return _run_mysql_analysis(request)
        if input_source == "manifest":
            return _run_manifest_analysis(request)
    except DatabaseInputError as exc:
        raise AnalysisJobError(exc.code, str(exc), retryable=exc.retryable) from exc
    except (NoticeInputError, ReviewInputError) as exc:
        raise AnalysisJobError(exc.code, str(exc)) from exc
    raise AnalysisJobError("INPUT_SOURCE_NOT_CONFIGURED", "BIDPATCH_INPUT_SOURCE에는 manifest 또는 mysql을 사용해 주세요.")


def _run_mysql_analysis(request: AnalysisJobRequest) -> AnalysisJobResult:
    source = configured_mysql_source()
    if isinstance(request, InitialChecklistRequest):
        return analyze_initial_checklist(source.load_initial_checklist(request), model_name=configured_model())
    if isinstance(request, RevisionRequest):
        return analyze_revision_documents(source.load_revision(request), model_name=configured_model())
    return analyze_document_review(source.load_review(request), model_name=configured_model())


def _run_manifest_analysis(request: AnalysisJobRequest) -> AnalysisJobResult:
    document_root = os.environ.get("BIDPATCH_DOCUMENT_ROOT") or None
    if isinstance(request, DocumentReviewRequest):
        review_manifest_path = os.environ.get("BIDPATCH_REVIEW_MANIFEST")
        if not review_manifest_path:
            raise AnalysisJobError("INPUT_SOURCE_NOT_CONFIGURED", "서류 검토용 입력이 설정되지 않았습니다.")
        inputs = load_review_input(request, manifest_path=review_manifest_path, document_root=document_root)
        return analyze_document_review(inputs, model_name=configured_model())

    manifest_path = os.environ.get("BIDPATCH_NOTICE_MANIFEST")
    if isinstance(request, InitialChecklistRequest):
        if not manifest_path:
            raise AnalysisJobError("INPUT_SOURCE_NOT_CONFIGURED", "최초 체크리스트용 공고 입력이 설정되지 않았습니다.")
        documents = load_initial_checklist_documents(
            request, manifest_path=manifest_path, document_root=document_root,
        )
        return analyze_initial_checklist(documents, model_name=configured_model())

    if manifest_path:
        model_name = configured_model()
        revision = load_revision_documents(request, manifest_path=manifest_path, document_root=document_root)
        return analyze_revision_documents(revision, model_name=model_name)

    fixture_path = os.environ.get("BIDPATCH_REVISION_FIXTURE")
    if not fixture_path:
        raise AnalysisJobError("INPUT_SOURCE_NOT_CONFIGURED", "이 분석 유형의 입력 연결이 준비되지 않았습니다.")
    try:
        return analyze_revision(request, fixture_path=fixture_path, model_name=configured_model())
    except RevisionInputError as exc:
        raise AnalysisJobError("INVALID_ANALYSIS_INPUT", "요청한 기준 버전의 예제 입력을 읽을 수 없습니다.") from exc


def execute_job(
    analysis_id: str,
    payload: dict[str, Any],
    *,
    run_job: AnalysisRunner = run_local_analysis,
) -> dict[str, Any] | AnalysisFailure:
    """Compute one outcome. The worker alone decides whether and when to persist it."""
    def log_failure(category: str, exc: Exception, *, level: int = logging.WARNING) -> None:
        fields = diagnostics(exc)
        record("analysis.failed", category=category, **fields)
        # Invalid payloads and SDK/validation errors can contain source text or credentials.
        kind = payload.get("type") if isinstance(payload, dict) else None
        if not isinstance(kind, str) or kind not in RESULT_MODELS:
            kind = "UNKNOWN"
        logger.log(
            level, "analysis_failed analysis_id=%s type=%s category=%s exception=%s%s",
            analysis_id, kind, category, type(exc).__name__,
            "".join(f" {key}={value}" for key, value in fields.items()),
        )

    token = evidence_analysis_id.set(analysis_id)
    try:
        request = request_adapter.validate_python(payload)
        trace = current_trace()
        if trace is not None:
            source = os.environ.get("BIDPATCH_INPUT_SOURCE", "manifest")
            if (source == "manifest" and isinstance(request, RevisionRequest)
                    and not os.environ.get("BIDPATCH_NOTICE_MANIFEST") and os.environ.get("BIDPATCH_REVISION_FIXTURE")):
                source = "fixture"
            if run_job is not run_local_analysis or source not in {"mysql", "manifest", "fixture"}:
                source = "unknown"
            trace.emit("input.selected", sourceMode=source, executionMode=trace.mode)
        with capture_job(analysis_id, request):
            raw = run_job(request)
            with validating("response"):
                result = RESULT_MODELS[request.type].model_validate(raw)
                output = result.model_dump(mode="json")
                if any(output[k] != v for k, v in payload.items() if k != "type"):
                    raise ValidationIssue("SOURCE_MISMATCH", "분석 결과의 ID가 요청과 일치하지 않습니다.")
                capture_response(output)
                return output
    except AnalysisJobError as exc:
        log_failure("job_input", exc)
        return exc.failure
    except NoticeCoverageError as exc:
        log_failure("notice_coverage", exc)
        return AnalysisFailure(code="ANALYSIS_FAILED", detail=public_detail(exc), retryable=False)
    except (APIConnectionError, RateLimitError, InternalServerError) as exc:
        log_failure("model_unavailable", exc)
        return AnalysisFailure(code="MODEL_UNAVAILABLE", detail="모델 API 호출에 일시적으로 실패했습니다.", retryable=True)
    except (OpenAIError, ValueError) as exc:
        log_failure("model_error" if isinstance(exc, OpenAIError) else "validation", exc)
        return AnalysisFailure(code="ANALYSIS_FAILED", detail="분석 결과를 생성하거나 검증할 수 없습니다.", retryable=False)
    except Exception as exc:
        log_failure("unexpected", exc, level=logging.ERROR)
        return AnalysisFailure(code="ANALYSIS_FAILED", detail="분석 작업을 완료할 수 없습니다.", retryable=False)
    finally:
        evidence_analysis_id.reset(token)
