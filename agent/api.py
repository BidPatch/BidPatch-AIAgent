"""HTTP entry points for the Spring backend and the existing local prototype."""

import logging
import os
import secrets
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi import Path as PathParameter
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from openai import APIConnectionError, InternalServerError, OpenAIError, RateLimitError
from pydantic import TypeAdapter

from .analysis import DEFAULT_MODEL, AnalysisRequest, AnalysisResult, analyze
from .contracts import (
    RESULT_MODELS,
    AcceptedAnalysis,
    AnalysisFailure,
    AnalysisJobRequest,
    AnalysisJobResult,
    AnalysisJobStatus,
    DocumentReviewRequest,
    InitialChecklistRequest,
    RevisionRequest,
)
from .initial_checklist import analyze_initial_checklist
from .job_store import IdempotencyConflict, JobStore
from .notice_loader import NoticeInputError, load_initial_checklist_documents, load_revision_documents
from .review import analyze_document_review
from .review_loader import ReviewInputError, load_review_input
from .revision import RevisionInputError, analyze_revision, analyze_revision_documents


ANALYSES_PATH = "/internal/v1/analyses"
DEFAULT_JOB_DB = Path(__file__).parent / ".local" / "analyses.sqlite3"
request_adapter = TypeAdapter(AnalysisJobRequest)
bearer = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)


class AnalysisJobError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.failure = AnalysisFailure(code=code, detail=detail, retryable=False)


def configured_model() -> str:
    if not os.environ.get("OPENAI_API_KEY"):
        raise AnalysisJobError("MODEL_NOT_CONFIGURED", "분석 서비스의 OpenAI API 키를 설정해 주세요.")
    return os.environ.get("BIDPATCH_MODEL", DEFAULT_MODEL)


def run_local_analysis(request: AnalysisJobRequest) -> AnalysisJobResult:
    document_root = os.environ.get("BIDPATCH_DOCUMENT_ROOT") or None
    if isinstance(request, DocumentReviewRequest):
        review_manifest_path = os.environ.get("BIDPATCH_REVIEW_MANIFEST")
        if not review_manifest_path:
            raise AnalysisJobError("INPUT_SOURCE_NOT_CONFIGURED", "서류 검토용 입력이 설정되지 않았습니다.")
        try:
            inputs = load_review_input(request, manifest_path=review_manifest_path, document_root=document_root)
        except ReviewInputError as exc:
            raise AnalysisJobError(exc.code, str(exc)) from exc
        return analyze_document_review(inputs, model_name=configured_model())

    manifest_path = os.environ.get("BIDPATCH_NOTICE_MANIFEST")
    if isinstance(request, InitialChecklistRequest):
        if not manifest_path:
            raise AnalysisJobError("INPUT_SOURCE_NOT_CONFIGURED", "최초 체크리스트용 공고 입력이 설정되지 않았습니다.")
        try:
            documents = load_initial_checklist_documents(
                request, manifest_path=manifest_path, document_root=document_root,
            )
        except NoticeInputError as exc:
            raise AnalysisJobError(exc.code, str(exc)) from exc
        return analyze_initial_checklist(documents, model_name=configured_model())

    fixture_path = os.environ.get("BIDPATCH_REVISION_FIXTURE")
    if not isinstance(request, RevisionRequest) or not (manifest_path or fixture_path):
        raise AnalysisJobError("INPUT_SOURCE_NOT_CONFIGURED", "이 분석 유형의 입력 연결이 준비되지 않았습니다.")
    model_name = configured_model()
    if manifest_path:
        try:
            documents = load_revision_documents(
                request,
                manifest_path=manifest_path,
                document_root=document_root,
            )
        except NoticeInputError as exc:
            raise AnalysisJobError(exc.code, str(exc)) from exc
        return analyze_revision_documents(documents, model_name=model_name)

    try:
        return analyze_revision(request, fixture_path=fixture_path, model_name=model_name)
    except RevisionInputError as exc:
        raise AnalysisJobError("INVALID_ANALYSIS_INPUT", "요청한 기준 버전의 예제 입력을 읽을 수 없습니다.") from exc


def create_app(
    *,
    job_db: str | Path | None = None,
    service_token: str | None = None,
    run_job: Callable[[AnalysisJobRequest], AnalysisJobResult] = run_local_analysis,
) -> FastAPI:
    store = JobStore(job_db or os.environ.get("BIDPATCH_AGENT_JOB_DB") or DEFAULT_JOB_DB)

    def execute_job(analysis_id: str) -> None:
        payload = store.claim(analysis_id)
        if payload is None:
            return

        try:
            request = request_adapter.validate_python(payload)
            result = RESULT_MODELS[request.type].model_validate(run_job(request))
            output = result.model_dump(mode="json")
            for field, value in payload.items():
                if field != "type" and output[field] != value:
                    raise ValueError(f"Analysis result does not match input field {field}.")
        except AnalysisJobError as exc:
            failure = exc.failure
        except (APIConnectionError, RateLimitError, InternalServerError):
            failure = AnalysisFailure(code="MODEL_UNAVAILABLE", detail="모델 API 호출에 일시적으로 실패했습니다.", retryable=True)
        except (OpenAIError, ValueError):
            failure = AnalysisFailure(code="ANALYSIS_FAILED", detail="분석 결과를 생성하거나 검증할 수 없습니다.", retryable=False)
        except Exception:
            logger.exception("Unexpected failure in analysis %s", analysis_id)
            failure = AnalysisFailure(code="ANALYSIS_FAILED", detail="분석 작업을 완료할 수 없습니다.", retryable=False)
        else:
            failure = None

        try:
            if failure is None:
                store.succeed(analysis_id, output)
            else:
                store.fail(analysis_id, failure.model_dump(mode="json"))
        except sqlite3.Error:
            logger.exception("Unable to save the final status for analysis %s", analysis_id)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        with store.worker_lock():
            store.initialize()
            interrupted = AnalysisFailure(
                code="ANALYSIS_INTERRUPTED",
                detail="분석 서비스가 종료되어 작업이 중단되었습니다. 새 시도로 다시 접수해 주세요.",
                retryable=True,
            )
            store.fail_interrupted_jobs(interrupted.model_dump(mode="json"))
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="bidpatch-analysis") as worker:
                application.state.worker = worker
                for analysis_id in store.queued_ids():
                    worker.submit(execute_job, analysis_id)
                yield

    application = FastAPI(title="BidPatch Analysis", lifespan=lifespan)

    def verify_service_token(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> None:
        expected = service_token if service_token is not None else os.environ.get("BIDPATCH_AGENT_SERVICE_TOKEN")
        if not expected:
            raise HTTPException(status_code=503, detail="분석 서비스 토큰을 설정해 주세요.")
        if credentials is None or not secrets.compare_digest(credentials.credentials.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="유효한 서비스 토큰이 필요합니다.", headers={"WWW-Authenticate": "Bearer"})

    @application.post(
        ANALYSES_PATH,
        status_code=202,
        response_model=AcceptedAnalysis,
        dependencies=[Depends(verify_service_token)],
    )
    def submit_analysis(
        request: AnalysisJobRequest,
        response: Response,
        idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1)],
    ) -> AcceptedAnalysis | JSONResponse:
        try:
            analysis_id, created = store.enqueue(idempotency_key, request.model_dump(mode="json"))
        except IdempotencyConflict:
            return JSONResponse(
                status_code=409,
                content={"code": "IDEMPOTENCY_CONFLICT", "message": "같은 키로 다른 분석 요청을 접수할 수 없습니다."},
            )
        if created:
            application.state.worker.submit(execute_job, analysis_id)
        response.headers["Location"] = f"{ANALYSES_PATH}/{analysis_id}"
        return AcceptedAnalysis(analysisId=analysis_id, status="QUEUED")

    @application.get(
        f"{ANALYSES_PATH}/{{analysisId}}",
        response_model=AnalysisJobStatus,
        dependencies=[Depends(verify_service_token)],
    )
    def get_analysis(analysis_id: Annotated[str, PathParameter(alias="analysisId")]) -> AnalysisJobStatus:
        job = store.get(analysis_id)
        if job is None:
            raise HTTPException(status_code=404, detail="분석 작업을 찾을 수 없습니다.")
        return AnalysisJobStatus.model_validate(job)

    application.post("/analyze")(analyze_notice)
    return application


def analyze_notice(request: AnalysisRequest) -> AnalysisResult:
    if not os.environ.get("OPENAI_API_KEY"):
        raise HTTPException(status_code=503, detail="분석 서비스의 OpenAI API 키를 설정해 주세요.")

    try:
        return analyze(request, model_name=os.environ.get("BIDPATCH_MODEL", DEFAULT_MODEL))
    except (OpenAIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="공고 분석 결과를 생성하거나 검증할 수 없습니다.") from exc


app = create_app()
