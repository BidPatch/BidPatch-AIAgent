"""HTTP entry points for the Spring backend and the existing local prototype."""

import logging
import os
import secrets
from collections.abc import Callable
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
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
from .database_input import DatabaseInputError, configured_mysql_source
from .initial_checklist import analyze_initial_checklist
from .job_store import IdempotencyConflict, JobStore
from .notice_loader import NoticeInputError, load_initial_checklist_documents, load_revision_documents
from .notice_result_validation import NoticeCoverageError
from .review import analyze_document_review
from .review_loader import ReviewInputError, load_review_input
from .revision import RevisionInputError, analyze_revision, analyze_revision_documents
from .worker import JobWorker, Outcome


ANALYSES_PATH = "/internal/v1/analyses"
DEFAULT_JOB_DB = Path(__file__).parent / ".local" / "analyses.sqlite3"
request_adapter = TypeAdapter(AnalysisJobRequest)
bearer = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)


class AnalysisJobError(Exception):
    def __init__(self, code: str, detail: str, *, retryable: bool = False) -> None:
        super().__init__(detail)
        self.failure = AnalysisFailure(code=code, detail=detail, retryable=retryable)


def configured_model() -> str:
    if not os.environ.get("OPENAI_API_KEY"):
        raise AnalysisJobError("MODEL_NOT_CONFIGURED", "분석 서비스의 OpenAI API 키를 설정해 주세요.")
    return os.environ.get("BIDPATCH_MODEL", DEFAULT_MODEL)


def run_mysql_analysis(request: AnalysisJobRequest) -> AnalysisJobResult:
    try:
        source = configured_mysql_source()
        if isinstance(request, InitialChecklistRequest):
            return analyze_initial_checklist(source.load_initial_checklist(request), model_name=configured_model())
        if isinstance(request, RevisionRequest):
            return analyze_revision_documents(source.load_revision(request), model_name=configured_model())
        return analyze_document_review(source.load_review(request), model_name=configured_model())
    except DatabaseInputError as exc:
        raise AnalysisJobError(exc.code, str(exc), retryable=exc.retryable) from exc
    except (NoticeInputError, ReviewInputError) as exc:
        raise AnalysisJobError(exc.code, str(exc)) from exc


def run_local_analysis(request: AnalysisJobRequest) -> AnalysisJobResult:
    input_source = os.environ.get("BIDPATCH_INPUT_SOURCE", "manifest")
    if input_source == "mysql":
        return run_mysql_analysis(request)
    if input_source != "manifest":
        raise AnalysisJobError("INPUT_SOURCE_NOT_CONFIGURED", "BIDPATCH_INPUT_SOURCE에는 manifest 또는 mysql을 사용해 주세요.")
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
    job_timeout_seconds: float | None = None,
    run_job: Callable[[AnalysisJobRequest], AnalysisJobResult] = run_local_analysis,
) -> FastAPI:
    store = JobStore(job_db or os.environ.get("BIDPATCH_AGENT_JOB_DB") or DEFAULT_JOB_DB)

    timeout = job_timeout_seconds
    if timeout is None:
        timeout = float(os.environ.get("BIDPATCH_AGENT_JOB_TIMEOUT_SECONDS", "900"))

    def execute_job(analysis_id: str, payload: dict) -> Outcome:
        try:
            request = request_adapter.validate_python(payload)
            result = RESULT_MODELS[request.type].model_validate(run_job(request))
            output = result.model_dump(mode="json")
            for field, value in payload.items():
                if field != "type" and output[field] != value:
                    raise ValueError(f"Analysis result does not match input field {field}.")
        except AnalysisJobError as exc:
            failure = exc.failure
        except NoticeCoverageError as exc:
            failure = AnalysisFailure(code="ANALYSIS_FAILED", detail=f"공고 요건 재검토가 필요합니다. {exc}", retryable=False)
        except (APIConnectionError, RateLimitError, InternalServerError):
            failure = AnalysisFailure(code="MODEL_UNAVAILABLE", detail="모델 API 호출에 일시적으로 실패했습니다.", retryable=True)
        except (OpenAIError, ValueError):
            failure = AnalysisFailure(code="ANALYSIS_FAILED", detail="분석 결과를 생성하거나 검증할 수 없습니다.", retryable=False)
        except Exception:
            logger.exception("Unexpected failure in analysis %s", analysis_id)
            failure = AnalysisFailure(code="ANALYSIS_FAILED", detail="분석 작업을 완료할 수 없습니다.", retryable=False)
        else:
            return output
        return failure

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
            with JobWorker(store, execute_job, timeout) as worker:
                application.state.worker = worker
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
            application.state.worker.wake.set()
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

    if os.environ.get("BIDPATCH_ENABLE_LEGACY_ANALYZE", "").strip().lower() == "true":
        application.post("/analyze", dependencies=[Depends(require_direct_loopback)])(analyze_notice)
    return application


def require_direct_loopback(request: Request) -> None:
    """The legacy Spring client is unauthenticated and must connect locally."""
    forwarded = any(
        name in {"forwarded", "x-real-ip"} or name.startswith("x-forwarded-")
        for name in request.headers
    )
    try:
        local = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    if forwarded or not local:
        raise HTTPException(status_code=403, detail="기존 동기 분석은 로컬 직접 연결만 허용합니다.")


def analyze_notice(request: AnalysisRequest) -> AnalysisResult:
    if not os.environ.get("OPENAI_API_KEY"):
        raise HTTPException(status_code=503, detail="분석 서비스의 OpenAI API 키를 설정해 주세요.")

    try:
        return analyze(request, model_name=os.environ.get("BIDPATCH_MODEL", DEFAULT_MODEL))
    except (OpenAIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="공고 분석 결과를 생성하거나 검증할 수 없습니다.") from exc


app = create_app()
