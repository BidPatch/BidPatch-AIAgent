# BidPatch 공고 정정 및 서류 검토

FastAPI는 Spring에서 ID 기반 분석 요청을 접수하고 결과 조회를 제공합니다. `INITIAL_CHECKLIST`는 공고 버전의 본문·첨부에서 최초 제출 요건과 근거를 정리합니다. `REVISION`은 지정된 두 공고 버전의 변경을 찾고 최신 체크리스트를 생성합니다. `DOCUMENT_REVIEW`는 검토에 고정된 체크리스트와 업로드 문서를 대조해 요건별 판정과 근거를 반환합니다.

요청이 들어오면 [api.py](api.py)가 인증과 작업 접수를 담당합니다. [worker.py](worker.py)는 대기 중인 작업을 가져와 실행 시간을 관리합니다. [analysis_service.py](analysis_service.py)는 설정된 입력 경로에서 자료를 읽고 해당 분석기를 호출한 뒤, 결과의 유형과 대상 ID가 요청과 일치하는지 확인합니다. 워커가 [job_store.py](job_store.py)를 통해 최종 결과나 실패 사유를 저장하면 Spring에서 조회할 수 있습니다.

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

워커는 실행 중에도 대기열을 확인합니다. 마지막 인수 시도에서 응답이 유실되면 작업 상태를 다시 조회합니다. 계산이 시작되지 않은 작업은 실제 저장 상태에 맞춰 실패로 전환하고 반영 여부까지 확인합니다. 이미 완료된 결과는 유지합니다. 작업 인수에 실패하면 다시 시도하고, 분석을 끝낸 뒤 SQLite 쓰기가 실패하면 메모리에 남은 결과만 다시 저장합니다. 인수나 결과 저장에 계속 실패하면 DB에 기록할 수 있는 시점에 `CLAIM_FAILED` 또는 `RESULT_PERSISTENCE_FAILED`로 종료합니다.

작업별 실행 제한은 기본 900초입니다. `BIDPATCH_AGENT_JOB_TIMEOUT_SECONDS`로 조정할 수 있습니다. 시간이 지나면 `ANALYSIS_TIMEOUT`으로 종료하고 늦은 응답은 버립니다. 이미 시작된 외부 모델 요청은 계속 진행될 수 있습니다. 지연된 두 호출이 모두 남아 있으면 새 작업은 `WORKER_BUSY`로 종료합니다. 이 경우와 위의 복구 실패는 새 키로 다시 시도할 수 있습니다.

## MySQL 읽기 뷰와 공용 원본

Spring의 MySQL 스키마에 `ai_*_v1` 읽기 뷰 6개를 적용한 뒤, 해당 뷰에 `SELECT` 권한이 있는 Agent 계정으로 연결합니다. 환경 변수는 Agent 프로세스에 설정합니다.

| 환경 변수 | 역할 |
|---|---|
| `BIDPATCH_INPUT_SOURCE` | `mysql`을 지정하면 DB를 사용합니다. 기본값은 `manifest`입니다. |
| `BIDPATCH_MYSQL_HOST` | Spring이 사용하는 MySQL 주소 |
| `BIDPATCH_MYSQL_PORT` | MySQL 포트, 기본값 `3306` |
| `BIDPATCH_MYSQL_DATABASE` | 읽기 뷰가 설치된 스키마 이름 |
| `BIDPATCH_MYSQL_USER` | 읽기 뷰 전용 사용자 |
| `BIDPATCH_MYSQL_PASSWORD` | 읽기 뷰 사용자 비밀번호 |
| `BIDPATCH_DOCUMENT_ROOT` | Spring이 저장한 원본 파일이 보이는 Agent의 읽기 전용 경로 |

MySQL 모드에서 Spring의 DB ID는 JSON 문자열로 전달합니다. 최초 체크리스트는 요청한 공고 버전의 본문과 첨부를 읽습니다. 정정 분석은 같은 공고의 연속 저장 버전과 조회 시점의 이전 `READY` 체크리스트를 읽습니다. 서류 검토는 `reviewId`로 고정된 체크리스트와 문서만 읽으므로 이후에 업로드한 보완본과 섞이지 않습니다.

본문 `document_ref`와 문서 `storage_key`는 원본 루트에 상대적인 저장 키입니다. PDF·DOCX·HWP·HWPX·XLSX를 파싱하며, 확장자가 없는 공고 본문·첨부·제출본과 `.hwp`/`.hwpx` 확장자가 실제 형식과 다른 한글 파일은 파일 시그니처로 형식을 확인합니다. 한 공고 버전에서 같은 저장 키를 가리키는 원본은 한 번만 읽습니다. 중복 첨부 ID는 대표 문서에 연결하고 지정된 해시를 모두 확인합니다. 저장된 원본 SHA-256이 있는 첨부는 바이트와 대조합니다. MySQL 읽기 모드는 공고·서류 원문 입력을 연결합니다. Spring이 분석을 예약하고 제품 DB에 결과를 반영하는 서비스는 별도로 연결합니다.

## 로컬 공고 원문 입력

[유네스코 원문 목록](examples/unesco-files.json)은 이 작업공간에 보관된 최초·정정 공고 여섯 파일을 가리킵니다. 다른 환경에서는 `BIDPATCH_DOCUMENT_ROOT`를 원문 목록의 `storage_key` 경로들이 들어 있는 디렉터리로 지정합니다. 생략하면 원문 목록 파일의 상위 디렉터리를 사용합니다.

원문 목록의 `versions` 배열에는 `id`, `notice_number`, `version_number`, `official_revision`, `body`, `attachments`를 넣습니다. 본문과 각 첨부에 `id`, `file_name`, `storage_key`를 지정하고, 보관 파일을 대조할 수 있도록 `content_sha256`을 함께 넣을 수 있습니다. `REVISION`은 같은 공고의 연속된 저장 순번을 비교합니다. 공식 차수와 저장 순번은 별도로 취급합니다.

PDF는 페이지별 텍스트를, DOCX·HWP·HWPX는 본문과 머리글·바닥글(및 HWP/HWPX 각주·미주)의 문단 및 표 행을 위치와 함께 추출합니다. HWP 5.0은 일반 압축 본문(`BodyText`)과 배포용 문서(`ViewText` AES-128-ECB)를 모두 지원합니다. XLSX는 보이는 시트의 보이는 행·열만 시트·행 위치와 함께 추출하고, 캐시 값이 없는 수식이나 이미지·차트는 부분 판독(`partial`)으로 표시합니다. 단순 수식은 연산자를 보존하고 복잡한 수식과 읽지 못한 대상은 앞뒤 구간을 분리합니다. 숨김 속성을 적용한 문구, 숨은 설명, 삭제된 변경이력과 숨긴 시트·행·열은 증빙에서 제외합니다. 파일 누락·해시 불일치·미지원 형식·암호화/DRM·추출 가능한 본문이 없는 경우 작업을 `FAILED`로 기록합니다. 공고 PDF에 내용이 있지만 텍스트로 읽을 수 없는 페이지가 있으면 해당 파일과 페이지를 표시합니다. OCR과 구형 MS Office 바이너리(`.doc`/`.xls`/`.ppt`)는 현재 지원 범위 밖입니다.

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

`REVISION`은 기존 버전 항목에 선택적 `checklist` 객체를 추가하면 저장된 `READY` 체크리스트를 참고합니다. 객체는 `id`, 해당 `noticeVersionId`, `status`, ID가 부여된 `items`를 담습니다. 각 이전 항목에 대해 최신 체크리스트와의 연결, 변경 내역에서 확인되는 통합·분할, 최신 원문을 인용한 철회 기록 중 하나를 검증합니다. 본문과 첨부에서 같은 종류의 제출 마감이 바뀌면 변경 내역과 최신 요건의 기한 및 양쪽 출처를 확인합니다. MySQL 뷰의 `bid_deadline_at`은 한국 시간으로 변환합니다. 원문 목록에 직접 넣을 때는 시간대를 포함한 ISO 8601 값을 사용합니다. 공식 입찰 마감만 바뀌었다면 변경 전후 근거를 요구하고, 개별 서류에 같은 마감을 임의로 지정하지 않습니다. 검증에 실패하면 새 결과를 저장하지 않고 `FAILED`를 반환합니다.

### 체크포인트 5 · 원문 근거 연결과 재검토

최초 체크리스트, 정정 분석, 제출 서류 검토에서 [원문 읽기 도구](analysis.py)가 각 블록에 작업별 `blockId`를 붙입니다. 모델은 ID와 원문 발췌문만 인용합니다. [근거 처리 코드](evidence.py)는 이 작업에서 실제로 읽은 블록을 찾아 Spring 응답에 필요한 버전, 대표 첨부 ID 또는 제출 문서 ID, 원래 위치를 채웁니다. 내부 ID는 Spring으로 보내지 않습니다.

| 검증 대상 | 적용하는 규칙 |
| --- | --- |
| 최초·정정 체크리스트 | 각 요건과 제출 단위에 근거가 하나 이상 필요합니다. 항목 제목은 Java `String.strip()` 기준으로 앞뒤 공백을 뺀 뒤 UTF-16 코드 단위 500개까지 허용합니다. |
| 정정 내역 | 변경 후에는 최신 공고 근거가 필요합니다. `UPDATED`에는 변경 전 근거도 필요합니다. 이전 체크리스트에서 이어받는 인용은 연결된 항목에서 읽은 원문 그대로만 사용할 수 있습니다. |
| 제출 서류 | `SATISFIED`와 `NEEDS_UPDATE`에는 업로드 문서 인용이 필요합니다. 공고 근거는 검토 기준으로 고정된 체크리스트에서 가져옵니다. |

필수 근거가 비었거나 ID, 출처, 인용문이 맞지 않으면 해당 근거만 모아 **같은 모델에 최대 한 번** 재검토를 요청합니다. 정상 항목, 판정, 일정은 바꿀 수 없습니다. 재검토에는 읽은 블록 중 원래 선택과 원문·단어 일치도에 따라 후보를 최대 6개씩 보냅니다. 입력이 64,000자를 넘으면 후보 수를 줄이고, 항목마다 한 블록도 온전히 담지 못하면 요청을 중단합니다. 후보에 적절한 근거가 없거나, 응답에 누락·중복·추가 항목이 있거나, 최종 검증이 실패하면 부분 결과를 반환하지 않습니다. 작업 전체를 새 키로 다시 접수하는 절차와는 별개입니다.

로그에서 `analysis_id`로 실패한 작업을 찾습니다. `evidence_invalid`의 `path`는 배열의 0번째부터 계산한 위치이며, `attempt=0`은 최초 응답, `attempt=1`은 재검토 단계입니다. 예를 들어 `path=submissionUnits[0].evidence[0] reason=EMPTY_EVIDENCE`는 첫 제출 단위에 필수 인용이 없었다는 뜻입니다. 오류 로그에는 원문이나 모델 응답 본문을 남기지 않습니다.

### 모델과 Python의 검증 범위

- 모델이 공고에서 의무와 적용 대상을 찾고, 비용 부담자·수량·부정·예외 조건을 해석합니다. 철회 여부도 전후 맥락을 읽고 판단합니다.
- Python은 공고 버전과 항목 ID, 읽은 원문의 위치와 인용문, 제출 기한, 체크리스트 연결을 확인합니다. 모델이 추가·수정으로 보고한 `REQUIREMENT`에는 최신 항목 번호가 필요합니다. 변경 내역과 연결된 항목은 같은 최신 원문 구절을 인용해야 합니다. 변경 유형이 `DOCUMENT`여도 최신 수량을 뒷받침하는 근거가 필요합니다. 부분 정정에서 그대로 유지하는 요건은 이전 근거를 유지할 수 있습니다.
- 인용은 공백 차이를 허용합니다. 두 인용이 일부만 겹쳐도 같은 문서 위치에서 공통 구간을 특정할 수 있어야 합니다. `2.2` 같은 규격 번호는 온전히 인용할 수 있지만 `2.21`의 일부인 `2.2`나 `12부`의 일부인 `2부`는 거절합니다. 같은 문구가 반복되면 앞뒤 문맥을 함께 인용합니다.
- 최초·정정·제출본 검토에서 같은 시간 해석 함수를 사용합니다. 예를 들어 `14:00~16:00`의 마감은 16시입니다. 한국어 날짜·오전과 오후·시간 범위·초·명시된 시간대·표에 나뉜 날짜와 시각을 대조합니다. 날짜만 있는 경우 자정을 임의로 부여하지 않습니다. 공고에서 명시된 제출 대상과 시각을 확인할 수 있는데 시각이 유효하지 않으면 원문 확인을 요청하며 분석을 실패 처리합니다. 자연어로만 표현된 상대 일정이나 적용 대상 해석은 모델이 담당합니다.
- 직전 체크리스트가 `READY`이면 모든 이전 항목에 처리 결과가 필요합니다. `previousItemId`가 없는 새 항목은 `ADDED`나 `UPDATED`의 `newItemPositions`에 연결해야 합니다. 모델이 신규 요건을 변경 내역과 체크리스트 양쪽에서 모두 빠뜨리면 구조 검사만으로 발견하기 어렵습니다.
- 정정 이력의 `beforeEvidence`와 체크리스트 항목의 `evidence`를 각각 검증하고 보존합니다. 한 문장이 바뀐 조건과 유지된 조건을 함께 설명하면 양쪽에 같은 문장을 인용할 수 있습니다. 이력에만 있는 인용을 체크리스트에 자동으로 추가하지 않습니다.
- 서류 검토에는 기준 공고 버전 ID와 항목별 근거를 함께 제공합니다. 여러 버전의 근거가 섞이면 변경된 값은 최신 근거를 따르도록 지시하고, 최신 근거에 명시된 규격 버전과 서류별 마감을 별도로 대조합니다. 공식 입찰 마감만 바뀐 경우에는 이전에 확인된 제안서 제출 기한을 유지할 수 있습니다.
- 직전 체크리스트가 준비되지 않았고 부분 정정에서 유지된 조건을 다시 언급하지 않으면 해당 조건은 직전 공고의 근거만으로 유지할 수 있습니다. MySQL 서류 검토에서는 `previousItemId` 없이 직전 공고를 인용한 경우 같은 공고의 직전 저장 버전과 첨부 ID를 확인합니다. 로컬 검토 목록만으로는 이 관계를 확인할 수 없습니다.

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

지정된 파일 중 하나라도 읽을 수 없으면 검토 작업은 `FAILED`가 되고, 실패한 파일과 재업로드 사유가 표시됩니다. 공고의 조건이 적용되지 않는다는 근거가 서류에 있으면 해당 항목을 `SATISFIED`로 표시하고 이유를 설명합니다. Python은 저장된 요건 ID마다 검토 결과가 한 건씩 있는지 확인하고, 파일 내용이 완전히 같은 중복본을 제외합니다.

같은 실적인지, 합산할 수 있는지, 표현이 달라도 요건을 충족하는지는 모델이 판단합니다. 불확실한 경우 모델이 `NEEDS_CONFIRMATION`과 확인할 내용을 반환합니다. Python은 명시된 제출 기한이나 양쪽에 각각 하나씩 적힌 동일 규격의 버전이 서로 다르면 `SATISFIED`를 `NEEDS_CONFIRMATION`으로 바꿉니다.

`MISSING`과 `NEEDS_UPDATE`는 지정된 모든 서류의 텍스트를 끝까지 확인하고 다음 조치를 기록해야 합니다. 이미지 등 판독하지 못한 영역이 남으면 누락 판정을 `NEEDS_CONFIRMATION`으로 바꾸고 확인할 파일을 안내합니다. 판독이 중단된 구간을 인용한 충족·보완 판단도 확인 대상으로 돌리고 해당 위치를 안내합니다. 파일 안의 다른 정상 문단은 계속 검토할 수 있습니다. 내부 읽기 도구의 `partial` 표시는 인용문이나 Spring 응답에 추가하지 않습니다.

## 기존 로컬 분석과 테스트

기본 설정에서는 기존 동기 `POST /analyze`를 등록하지 않으므로 이 경로의 요청은 404를 받습니다. 구형 Spring이 아직 이 경로를 호출하는 경우에만 로컬 Agent 실행 전에 아래처럼 설정합니다.

```sh
BIDPATCH_ENABLE_LEGACY_ANALYZE=true agent/.venv/bin/python -m uvicorn agent.api:app --host 127.0.0.1 --port 8000
```

이 동기 경로는 인증 없이 같은 기기에서 직접 연결하는 개발 용도입니다. 루프백 외부와 전달 헤더가 있는 요청은 403으로 거절합니다. 외부 프록시로 이 경로를 노출하지 마세요. 비동기 `/internal/v1/analyses`의 서비스 토큰 인증은 설정과 관계없이 유지됩니다.

CLI의 `--show-prompt`로 모델 호출 없이 프롬프트를 확인할 수 있습니다. 비동기 API에서 이미 추출된 예제 블록을 사용하려면 `BIDPATCH_NOTICE_MANIFEST`를 해제한 뒤 `BIDPATCH_REVISION_FIXTURE=agent/examples/notice-change.json`을 설정하고 `nv_01`, `nv_02`를 요청합니다.

```sh
agent/.venv/bin/python -m agent agent/examples/notice-change.json --show-prompt
agent/.venv/bin/python -m agent agent/examples/notice-change.json
agent/.venv/bin/python -m unittest discover -s agent/tests -v
```

### 실제 모델로 확인할 판단 사례

자동 테스트에서는 모델 응답을 고정하고 입력과 결과 검증을 확인합니다. 아래 사례는 실제 모델 응답을 원문과 대조할 때 사용합니다.

| 입력 | 기대하는 판단 |
|---|---|
| 유네스코 000 → 001 | 입찰서류 마감 연장과 웹 접근성 요구 추가를 모두 찾고, 인증심사비 부담자와 미준수 항목 무상 시정 의무를 각각 구분 |
| 무상 시정 조건에 대해 서류에 ‘추가 대가 없이 시정’ 또는 ‘무상 시정 불가’가 기재됨 | 첫 표현은 동등한 조건으로 인정하고 두 번째 표현은 충족으로 판정하지 않음 |
| 서류에 ‘실적 2건 미만’이 적혀 있거나 공공 실적 등 세부 조건이 따로 있음 | 제한어까지 인용하고 전체 수량과 하위 조건을 모두 검토 |
| 협정서 면제 조항 다음 문단에서 공동수급자는 제출하도록 정함 | 조건부 면제를 유지하고 전체 철회로 처리하지 않음 |
| 제안서에 구버전과 신규 규격이 함께 등장함 | 새 기준을 실제로 적용하는지 문맥을 확인하고 근거가 불충분하면 확인 요청 |
