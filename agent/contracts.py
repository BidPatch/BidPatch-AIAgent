"""Request and response models for the Spring analysis API."""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


Identifier = Annotated[str, Field(min_length=1)]
Position = Annotated[int, Field(ge=1)]
AnalysisType = Literal["INITIAL_CHECKLIST", "REVISION", "DOCUMENT_REVIEW"]
AnalysisStatus = Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED"]
ReviewItemStatus = Literal["SATISFIED", "NEEDS_UPDATE", "MISSING", "NEEDS_CONFIRMATION"]


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InitialChecklistRequest(WireModel):
    type: Literal["INITIAL_CHECKLIST"]
    noticeVersionId: Identifier


class RevisionRequest(WireModel):
    type: Literal["REVISION"]
    fromVersionId: Identifier
    toVersionId: Identifier


class DocumentReviewRequest(WireModel):
    type: Literal["DOCUMENT_REVIEW"]
    reviewId: Identifier


AnalysisJobRequest = Annotated[
    InitialChecklistRequest | RevisionRequest | DocumentReviewRequest,
    Field(discriminator="type"),
]


class AcceptedAnalysis(WireModel):
    analysisId: Identifier
    status: Literal["QUEUED"] = "QUEUED"


class AnalysisFailure(WireModel):
    code: Identifier
    detail: str
    retryable: bool


class NoticeEvidence(WireModel):
    noticeVersionId: Identifier
    attachmentId: Identifier | None
    location: str
    excerpt: str


class DocumentEvidence(WireModel):
    documentId: Identifier
    location: str
    excerpt: str


class ChecklistFields(WireModel):
    title: str
    applicability: str | None
    requiredDocuments: list[str]
    criteria: str | None
    dueAt: datetime | None
    submissionMethod: str | None


class ChecklistItem(ChecklistFields):
    evidence: list[NoticeEvidence]
    position: Position
    previousItemId: Identifier | None


class StoredChecklistItem(ChecklistItem):
    id: Identifier


class StoredChecklist(WireModel):
    id: Identifier
    noticeVersionId: Identifier
    status: Literal["QUEUED", "RUNNING", "READY", "FAILED"]
    items: list[StoredChecklistItem]


class SubmissionFields(WireModel):
    unitCode: Identifier
    label: str
    applicability: str | None


class SubmissionUnit(SubmissionFields):
    evidence: list[NoticeEvidence]


class ChangeFields(WireModel):
    category: Identifier
    kind: Identifier
    summary: str


class RevisionChange(ChangeFields):
    beforeEvidence: list[NoticeEvidence]
    afterEvidence: list[NoticeEvidence]
    previousItemIds: list[Identifier]
    newItemPositions: list[Position]


class ReviewFields(WireModel):
    checklistItemId: Identifier
    status: ReviewItemStatus
    reason: str
    nextAction: str | None


class DocumentReviewItem(ReviewFields):
    noticeEvidence: list[NoticeEvidence]
    documentEvidence: list[DocumentEvidence]


class InitialChecklistResult(WireModel):
    noticeVersionId: Identifier
    checklistItems: list[ChecklistItem]
    submissionUnits: list[SubmissionUnit]


class RevisionResult(WireModel):
    fromVersionId: Identifier
    toVersionId: Identifier
    changes: list[RevisionChange]
    checklistItems: list[ChecklistItem]
    submissionUnits: list[SubmissionUnit]


class DocumentReviewResult(WireModel):
    reviewId: Identifier
    items: list[DocumentReviewItem]


AnalysisJobResult = InitialChecklistResult | RevisionResult | DocumentReviewResult


RESULT_MODELS: dict[AnalysisType, type[AnalysisJobResult]] = {
    "INITIAL_CHECKLIST": InitialChecklistResult,
    "REVISION": RevisionResult,
    "DOCUMENT_REVIEW": DocumentReviewResult,
}


class AnalysisJobStatus(WireModel):
    analysisId: Identifier
    type: AnalysisType
    status: AnalysisStatus
    result: AnalysisJobResult | None
    failure: AnalysisFailure | None

    @model_validator(mode="after")
    def validate_payload(self) -> Self:
        if self.status == "SUCCEEDED":
            if self.failure is not None or not isinstance(self.result, RESULT_MODELS[self.type]):
                raise ValueError("성공한 작업은 분석 유형에 맞는 결과를 포함해야 합니다.")
        elif self.status == "FAILED":
            if self.result is not None or self.failure is None:
                raise ValueError("실패한 작업은 실패 정보만 포함해야 합니다.")
        elif self.result is not None or self.failure is not None:
            raise ValueError("대기 또는 실행 중인 작업에는 결과나 실패 정보가 없어야 합니다.")
        return self
