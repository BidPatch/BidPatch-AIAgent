"""Explicit no-model entry point for the seeded document-review demo."""

import os

from fastapi import FastAPI

from .api import DEFAULT_JOB_DB, AnalysisJobError, create_app
from .contracts import (
    AnalysisJobRequest,
    DocumentEvidence,
    DocumentReviewItem,
    DocumentReviewRequest,
    DocumentReviewResult,
)
from .review_loader import ReviewInputError, load_review_input


DEMO_FILE_NAME = "example-proof.docx"
DEMO_PROOF = "유사 사업 수행 실적 추가 1건 (예시)"
DEMO_TITLE = "유사 사업 실적증명서"
DEMO_CRITERIA = "유사 사업 수행 실적 2건 이상"


def _run_demo_review(request: AnalysisJobRequest) -> DocumentReviewResult:
    if not isinstance(request, DocumentReviewRequest):
        raise AnalysisJobError("DEMO_INPUT_UNSUPPORTED", "시연 모드는 지정된 서류 검토만 지원합니다.")

    manifest_path = os.environ.get("BIDPATCH_REVIEW_MANIFEST")
    if not manifest_path:
        raise AnalysisJobError("INPUT_SOURCE_NOT_CONFIGURED", "시연용 검토 목록을 설정해 주세요.")
    try:
        inputs = load_review_input(
            request,
            manifest_path=manifest_path,
            document_root=os.environ.get("BIDPATCH_DOCUMENT_ROOT") or None,
        )
    except ReviewInputError as exc:
        raise AnalysisJobError(exc.code, str(exc)) from exc

    unsupported = "등록된 서류 또는 체크리스트가 시연 예제와 일치하지 않습니다."
    if len(inputs.checklist.items) != 1 or len(inputs.documents) != 1:
        raise AnalysisJobError("DEMO_INPUT_UNSUPPORTED", unsupported)
    item = inputs.checklist.items[0]
    document = inputs.documents[0]
    proof = next((block for block in document.blocks if block.text == DEMO_PROOF), None)
    if (
        item.title != DEMO_TITLE
        or item.criteria != DEMO_CRITERIA
        or document.name != DEMO_FILE_NAME
        or proof is None
    ):
        raise AnalysisJobError("DEMO_INPUT_UNSUPPORTED", unsupported)

    return DocumentReviewResult(
        reviewId=inputs.review_id,
        items=[
            DocumentReviewItem(
                checklistItemId=item.id,
                status="NEEDS_UPDATE",
                reason="시연 서류에서 유사 사업 수행 실적 1건을 확인했습니다. 공고는 2건 이상을 요구합니다.",
                nextAction="유사 사업 실적증명서 1건을 추가해 주세요.",
                noticeEvidence=item.evidence,
                documentEvidence=[
                    DocumentEvidence(documentId=document.document_id, location=proof.locator, excerpt=proof.text)
                ],
            )
        ],
    )


def create_demo_app() -> FastAPI:
    job_db = os.environ.get("BIDPATCH_AGENT_JOB_DB") or DEFAULT_JOB_DB.with_name("analyses-demo.sqlite3")
    application = create_app(job_db=job_db, run_job=_run_demo_review)
    application.title = "BidPatch Analysis Demo"
    application.router.routes = [route for route in application.router.routes if getattr(route, "path", None) != "/analyze"]
    return application
