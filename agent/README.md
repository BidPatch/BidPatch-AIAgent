# BidPatch 공고 정정 및 서류 검토

FastAPI는 Spring에서 ID 기반 분석 요청을 접수하고 결과 조회를 제공합니다. `INITIAL_CHECKLIST`는 공고 버전의 본문·첨부에서 최초 제출 요건과 근거를 정리합니다. `REVISION`은 지정된 두 공고 버전의 변경을 찾고 최신 체크리스트를 생성합니다. `DOCUMENT_REVIEW`는 검토에 고정된 체크리스트와 업로드 문서를 대조해 요건별 판정과 근거를 반환합니다.

## Spring 내부 API 실행

저장소 루트에서 Python 3.11 이상으로 실행합니다. 실제 모델 실행에는 `OPENAI_API_KEY`를 환경에 설정합니다. 모델 ID는 `BIDPATCH_MODEL`로 지정할 수 있으며 기본값은 `gpt-6.2-astra`입니다.

```sh
python3.12 -m venv agent/.venv
agent/.venv/bin/python -m pip install -r agent/requirements.txt
export BIDPATCH_AGENT_SERVICE_TOKEN="$(agent/.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export BIDPATCH_NOTICE_MANIFEST=agent/examples/unesco-files.json
export BIDPATCH_DOCUMENT_ROOT=../output/bidpatch/first-replay
agent/.venv/bin/python -m uvicorn agent.api:app --host 127.0.0.1 --port 8000
```

서버와 요청을 보내는 환경에 같은 `BIDPATCH_AGENT_SERVICE_TOKEN`을 설정합니다. 접수 응답의 `Location`으로 작업 상태와 결과를 조회합니다.

```sh
curl -i http://127.0.0.1:8000/internal/v1/analyses \
  -H "Authorization: Bearer $BIDPATCH_AGENT_SERVICE_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: analysis:revision:unesco-v2:1' \
  -d '{"type":"REVISION","fromVersionId":"unesco-v1","toVersionId":"unesco-v2"}'

curl 'http://127.0.0.1:8000/internal/v1/analyses/<analysisId>' \
  -H "Authorization: Bearer $BIDPATCH_AGENT_SERVICE_TOKEN"
```

| 요청 유형 | 대상 ID 필드 | 성공 결과 |
|---|---|---|
| `INITIAL_CHECKLIST` | `noticeVersionId` | `checklistItems`, `submissionUnits` |
| `REVISION` | `fromVersionId`, `toVersionId` | `changes`, `checklistItems`, `submissionUnits` |
| `DOCUMENT_REVIEW` | `reviewId` | `items` |

접수 직후 `202`와 작업 ID가 반환됩니다. 같은 키에 같은 요청을 보내면 같은 ID를 받습니다. 같은 키에 본문이 달라지면 `409 IDEMPOTENCY_CONFLICT`가 반환됩니다. 조회 결과의 상태는 `QUEUED`, `RUNNING`, `SUCCEEDED`, `FAILED`이며 실패 응답에는 `failure`가 들어갑니다.

작업 상태는 FastAPI 전용 SQLite에 저장합니다. 기본 파일은 `agent/.local/analyses.sqlite3`이며 `BIDPATCH_AGENT_JOB_DB`로 변경할 수 있습니다. macOS와 Linux에서 SQLite 파일마다 Agent 프로세스 하나가 작업을 처리합니다. 재시작하면 대기 작업을 이어서 실행하고, 이전 실행에서 중단된 작업을 `FAILED`와 `ANALYSIS_INTERRUPTED`로 기록합니다. 이 실패의 `retryable` 값은 `true`입니다. 같은 요청 키로 다시 접수하면 기존 작업 ID가 반환됩니다. Spring에서 새 시도에 새 `Idempotency-Key`를 사용하면 해당 분석을 처음부터 다시 실행합니다.

## 공고 원문 입력

[유네스코 원문 목록](examples/unesco-files.json)은 이 작업공간에 보관된 최초·정정 공고 여섯 파일을 가리킵니다. 다른 환경에서는 `BIDPATCH_DOCUMENT_ROOT`를 원문 목록의 `storage_key` 경로들이 들어 있는 디렉터리로 지정합니다. 생략하면 원문 목록 파일의 상위 디렉터리를 사용합니다.

원문 목록의 `versions` 배열에는 `id`, `notice_number`, `version_number`, `official_revision`, `body`, `attachments`를 넣습니다. 본문과 각 첨부에 `id`, `file_name`, `storage_key`를 지정하고, 보관 파일을 대조할 수 있도록 `content_sha256`을 함께 넣을 수 있습니다. `REVISION`은 같은 공고의 연속된 저장 순번을 비교합니다. 공식 차수와 저장 순번은 별도로 취급합니다.

PDF는 페이지별 텍스트를, DOCX는 본문 문단과 표 행을 위치와 함께 추출합니다. 파일 누락·해시 불일치·미지원 형식·추출 가능한 본문이 없는 경우 작업을 `FAILED`로 기록합니다. 공고 PDF에 내용이 있지만 텍스트로 읽을 수 없는 페이지가 있으면 해당 파일과 페이지를 표시합니다. OCR과 HWP/HWPX는 현재 지원 범위 밖입니다.

실제 공유 DB·파일 저장소 연동은 팀의 저장 경로 계약에 맞춰 붙일 단계입니다.

## 최초 체크리스트와 정정 분석

최초 체크리스트는 제출 대상, 필요한 서류, 판단 기준, 제출 기한과 방법을 원문 근거와 함께 기록합니다. `submissionUnits`는 가격입찰서, 기술제안서처럼 별도로 제출하는 단위를 나타냅니다. Spring이 체크리스트를 저장하면서 항목 ID를 부여하면, 이후 업로드 검토에서 같은 항목 ID를 기준으로 서류를 대조할 수 있습니다.

`INITIAL_CHECKLIST`는 원문 목록에서 지정한 `noticeVersionId`의 본문과 첨부를 읽습니다. 위 설정으로 최초 유네스코 공고를 분석할 수 있습니다.

```sh
curl -i http://127.0.0.1:8000/internal/v1/analyses \
  -H "Authorization: Bearer $BIDPATCH_AGENT_SERVICE_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: analysis:initial_checklist:unesco-v1:1' \
  -d '{"type":"INITIAL_CHECKLIST","noticeVersionId":"unesco-v1"}'
```

`REVISION`은 기존 버전 항목에 선택적 `checklist` 객체를 추가하면 저장된 `READY` 체크리스트를 참고합니다. 객체는 `id`, 해당 `noticeVersionId`, `status`, ID가 부여된 `items`를 담습니다. 각 이전 항목에 대해 최신 체크리스트와의 연결, 변경 내역에서 확인되는 통합·분할, 최신 원문으로 확인된 철회 중 하나를 검증합니다. 두 공고 본문에서 같은 종류의 제출 마감을 명확히 읽을 수 있고 시간이 바뀌었다면, 변경 내역과 최신 체크리스트 양쪽에서 새 일정과 근거를 확인합니다. 검증에 실패하면 새 결과를 저장하지 않고 `FAILED`를 반환합니다.

## 업로드 서류 검토

로컬 검토 목록을 `BIDPATCH_REVIEW_MANIFEST`로 지정합니다. `reviews` 배열의 각 항목에는 검토 `id`, 기준 `checklist`, 검토에 고정된 `documents` 배열을 넣습니다. `checklist`에는 `id`, `noticeVersionId`, `status: READY`, `items`가 필요합니다. `items`는 제출 체크리스트 항목에 `id`가 붙은 형식입니다. 각 문서에는 원래 `id`, `file_name`, `storage_key`를 지정하고, 사용 가능한 경우 `content_sha256`을 넣을 수 있습니다. 파일은 `BIDPATCH_DOCUMENT_ROOT` 또는 검토 목록 파일의 상위 디렉터리를 기준으로 찾습니다. [테스트용 검토 목록 예시](tests/test_document_review.py)

설정을 마친 뒤 기존 접수 API에 검토 ID를 보냅니다. `reviewId`는 목록에 기록된 검토 ID로 바꿉니다. 접수 응답의 `Location`으로 결과를 조회합니다.

```sh
curl -i http://127.0.0.1:8000/internal/v1/analyses \
  -H "Authorization: Bearer $BIDPATCH_AGENT_SERVICE_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: analysis:document_review:rev_02:1' \
  -d '{"type":"DOCUMENT_REVIEW","reviewId":"rev_02"}'
```

지정된 파일 중 하나라도 읽을 수 없으면 검토 작업은 `FAILED`가 되고, 실패한 파일과 재업로드 사유가 표시됩니다. 공고의 조건이 적용되지 않는다는 근거가 서류에 있으면 해당 항목을 `SATISFIED`로 표시하고 이유를 설명합니다. 적용 여부가 불명확한 요건은 `NEEDS_CONFIRMATION`으로 둡니다.

## 기존 로컬 분석과 테스트

이전 동기 `POST /analyze`와 CLI는 기존 공고 쌍과 선택적 제출본을 처리합니다. `--show-prompt`로 모델 호출 없이 프롬프트를 확인할 수 있습니다. 비동기 API에서 이미 추출된 예제 블록을 사용하려면 `BIDPATCH_NOTICE_MANIFEST`를 해제한 뒤 `BIDPATCH_REVISION_FIXTURE=agent/examples/notice-change.json`을 설정하고 `nv_01`, `nv_02`를 요청합니다.

```sh
agent/.venv/bin/python -m agent agent/examples/notice-change.json --show-prompt
agent/.venv/bin/python -m agent agent/examples/notice-change.json
agent/.venv/bin/python -m unittest discover -s agent/tests -v
```
