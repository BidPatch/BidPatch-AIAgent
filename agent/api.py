"""HTTP entry points for the Spring backend and the existing local prototype."""

import os
import secrets
from contextlib import asynccontextmanager
from functools import partial
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi import Path as PathParameter
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from openai import OpenAIError

from .analysis import AnalysisRequest, AnalysisResult, analyze
from .analysis_service import AnalysisJobError, AnalysisRunner, configured_model, execute_job, run_local_analysis
from .contracts import AcceptedAnalysis, AnalysisFailure, AnalysisJobRequest, AnalysisJobStatus
from .job_store import IdempotencyConflict, JobStore
from .worker import JobWorker


ANALYSES_PATH = "/internal/v1/analyses"
DEFAULT_JOB_DB = Path(__file__).parent / ".local" / "analyses.sqlite3"
bearer = HTTPBearer(auto_error=False)


def create_app(
    *,
    job_db: str | Path | None = None,
    service_token: str | None = None,
    job_timeout_seconds: float | None = None,
    run_job: AnalysisRunner = run_local_analysis,
    trace_mode: str = "unknown",
    trace_enabled: bool = True,
) -> FastAPI:
    store = JobStore(job_db or os.environ.get("BIDPATCH_AGENT_JOB_DB") or DEFAULT_JOB_DB)

    timeout = job_timeout_seconds
    if timeout is None:
        timeout = float(os.environ.get("BIDPATCH_AGENT_JOB_TIMEOUT_SECONDS", "900"))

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
            calculate = partial(execute_job, run_job=run_job)
            with JobWorker(store, calculate, timeout, trace_mode=trace_mode, trace_enabled=trace_enabled) as worker:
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
            analysis_id = application.state.worker.submit(idempotency_key, request.model_dump(mode="json"))
        except IdempotencyConflict:
            application.state.worker.traces.request("request.conflict", request.type)
            return JSONResponse(
                status_code=409,
                content={"code": "IDEMPOTENCY_CONFLICT", "message": "같은 키로 다른 분석 요청을 접수할 수 없습니다."},
            )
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
    try:
        return analyze(request, model_name=configured_model())
    except AnalysisJobError as exc:
        raise HTTPException(status_code=503, detail=exc.failure.detail) from exc
    except (OpenAIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="공고 분석 결과를 생성하거나 검증할 수 없습니다.") from exc


app = create_app()
