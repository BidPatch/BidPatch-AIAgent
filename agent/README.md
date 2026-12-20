# BidPatch 공고 정정 및 서류 검토

FastAPI는 Spring에서 ID 기반 분석 요청을 접수하고 결과 조회를 제공합니다. `INITIAL_CHECKLIST`는 공고 버전의 본문·첨부에서 최초 제출 요건과 근거를 정리합니다. `REVISION`은 지정된 두 공고 버전의 변경을 찾고 최신 체크리스트를 생성합니다. `DOCUMENT_REVIEW`는 검토에 고정된 체크리스트와 업로드 문서를 대조해 요건별 판정과 근거를 반환합니다.

요청이 들어오면 [api.py](api.py)가 인증과 작업 접수를 담당합니다. [worker.py](worker.py)는 대기 중인 작업을 가져와 실행 시간을 관리합니다. [analysis_service.py](analysis_service.py)는 설정된 입력 경로에서 자료를 읽고 해당 분석기를 호출한 뒤, 결과의 유형과 대상 ID가 요청과 일치하는지 확인합니다. 워커가 [job_store.py](job_store.py)를 통해 최종 결과나 실패 사유를 저장하면 Spring에서 조회할 수 있습니다.

## 체크포인트 9 재현

처음 실행할 때는 [저장소 루트의 1A](../README.md)를 사용합니다. 유료 호출과 별도 원본 없이 가상 자료를 생성하고 검증합니다. [실행 기록 설명](examples/cp9/README.md)에서 Spring 기록과의 연결 방식을 확인하세요.

## Spring 내부 API 실행

아래는 별도 원본을 보유한 경우에만 사용하는 유네스코 manifest 예시입니다. 저장소에 원본 6개를 재배포하지 않습니다. MySQL 운영 연동은 아래의 읽기 뷰 설정을 사용합니다. 저장소 루트에서 Python 3.11 이상으로 실행합니다. 실제 모델 실행에는 `OPENAI_API_KEY`를 환경에 설정합니다. 모델 ID는 `BIDPATCH_MODEL`로 지정할 수 있으며 기본값은 `gpt-6.2-astra`입니다.

```sh
python3.12 -m venv agent/.venv
agent/.venv/bin/python -m pip install -r agent/requirements.txt
export BIDPATCH_AGENT_SERVICE_TOKEN="$(agent/.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export BIDPATCH_NOTICE_MANIFEST=agent/examples/unesco-files.json
export BIDPATCH_DOCUMENT_ROOT="${BIDPATCH_DOCUMENT_ROOT:?유네스코 원본 6개를 준비한 경로를 먼저 지정하세요}"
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

## 체크포인트 8 · 실행 기록과 제출 자료

비동기 분석은 작업 DB 옆의 `traces/<analysisId>/`에 시간순 기록 `events.jsonl`과 집계 `summary.json`을 만듭니다. 기존 API와 DB 스키마는 그대로 사용합니다. 새 워커가 처리한 작업부터 기록하며 과거 분석의 도구 호출을 추정하지 않습니다.

1. FastAPI가 접수한 분석 ID로 워커와 분석 스레드를 연결합니다. 동일 키 재접수와 충돌은 `traces/requests.jsonl`에서 확인합니다. GET 조회는 실행 횟수에 포함하지 않습니다.
2. Deep Agents와 인용 보정 호출을 관찰해 모델·도구의 시작과 종료, 실제 반환한 블록, 검증 결과를 기록합니다. `B1.2`는 첫 문서의 두 번째 블록이고 `P1.2`는 이전 요건 첫 항목의 두 번째 저장 근거입니다. `Q01`은 해당 체크리스트의 첫 항목입니다. 서류 검토는 모델이 반환한 배열 순서가 바뀌어도 원래 요건 ID로 연결합니다.
3. 워커가 작업을 저장하면 기록기가 기존 DB를 읽기 전용으로 다시 엽니다. `jobStatus`는 DB 결과이며 `traceStatus`는 추적 품질입니다. 저장과 기록은 비동기이므로 상태 조회 직후에는 요약이 아직 없을 수 있습니다. 실패를 온전히 관찰하면 `FAILED`와 `COMPLETE`가 함께 나올 수 있습니다.
4. 기록 손상, 미종료 호출, 판정·근거 불일치, 쓰기 실패가 있으면 `PARTIAL` 또는 `UNAVAILABLE`로 표시합니다. 내보내기에서 다시 검증하며 완전한 사례만 묶습니다. 기록 때문에 모델에 재요청하지 않습니다. 토큰은 응답에서 확인한 값만 합산하고 캐시·추론 세부 값은 중복해서 더하지 않습니다. 누락 시 `usageComplete=false`입니다.

### 네트워크 없이 가상 서류 5건 재현

저장소 루트에서 실행합니다. 기존 경로에 덮어쓰지 않으므로 새 폴더를 지정합니다. 아래 명령은 모의 모델, 실제 Deep Agents 그래프와 도구, FastAPI, 임시 작업 DB를 사용합니다. 가상 문서 생성과 실제 모델 검증 절차는 [예제 안내](examples/cp8/README.md)를 참고하세요.

```sh
qa=agent/.local/cp8
agent/.venv/bin/python -m agent.trace_demo --out "$qa"
agent/.venv/bin/python -m agent.trace_export bundle \
  --db "$qa/jobs.sqlite3" --cases "$qa/cases.json" --out "$qa/bundle"
```

생성한 `bundle/index.md`에서 사례별 설명서, 시간순 기록과 요약을 엽니다. `observations.json`에 실제 관측값과 기대값이 함께 남습니다. 입력 예제를 검토한 뒤 `bundle`에 `--include-demo-evidence`와 새 출력 경로를 지정하면 A~E의 첫 항목에 한해 인용과 사유를 로컬 설명서에 포함합니다. 이 옵션은 비식별 가상 서류에만 사용합니다. 해당 문구는 LangSmith 전송 파일에 포함되지 않습니다. 실행 버전을 확인했다면 `--source-commit`으로 40자리 Git 커밋을 추가할 수 있습니다.

한 작업을 확인하려면 아래 명령에 작업 DB와 202 응답의 ID를 넣습니다. 서버의 기본 DB는 `agent/.local/analyses.sqlite3`입니다.

```sh
agent/.venv/bin/python -m agent.trace_export inspect --db "$qa/jobs.sqlite3" --analysis-id "$ANALYSIS_ID"
```

다른 실행을 선별할 때는 `cases.json`의 사례명과 분석 ID를 고유하게 지정합니다. 사례명은 A~Z 또는 C01~C99입니다. `executionMode`를 지정하면 기록된 값과 대조합니다. 모의 실행은 `scripted`, 실제 모델로 실행하는 전용 QA는 `real`입니다. 일반 서버는 별도 확인이 없어 `unknown`으로 표시하고 API 키의 존재로 실행 방식을 추정하지 않습니다.

```json
{"cases":[{"caseId":"A","analysisId":"ana_00000000000000000000000000000000"}]}
```

### 선택한 기록의 LangSmith 전송

분석 중 별도 LangSmith 자동 전송은 끕니다. 기존 셸에서 구형 `LANGCHAIN_TRACING` 또는 `LANGCHAIN_HANDLER`를 설정했다면 해제하세요. 기존 프로젝트 이름을 지정하거나, 대신 `LANGSMITH_AGENT_ID`와 `LANGSMITH_AGENT_ENVIRONMENT`를 함께 지정합니다. 두 대상을 동시에 지정할 수 없습니다. 필요한 경우 `LANGSMITH_WORKSPACE_ID`와 `LANGSMITH_ENDPOINT`를 설정합니다. 미국·유럽 공식 호스트만 지원합니다.

```sh
export LANGSMITH_PROJECT=BidPatch-QA
agent/.venv/bin/python -m agent.trace_export langsmith --bundle "$qa/bundle" --dry-run
```

미리보기는 API 키와 네트워크 없이 `transport.json`만 읽습니다. 전송 필드, 대상, 사례별 실행 방식과 UUID, 자료 식별값을 확인하세요. 검토한 자료와 대상이 같을 때만 `--send`가 동작합니다. 전송 전용 셸의 `LANGSMITH_API_KEY`와 대상 프로젝트에 대한 읽기·쓰기 권한이 필요합니다. **아래 명령은 외부로 전송하며 LangSmith 이용량이 발생할 수 있습니다.**

```sh
agent/.venv/bin/python -m agent.trace_export langsmith --bundle "$qa/bundle" --send
```

전송기는 원래 시각과 상하 관계를 보존해 선택한 기록을 등록합니다. 웹에서는 원래 분석 시각이 포함되도록 조회 기간을 설정하세요. 분석을 다시 실행하거나 공개 링크를 만들지 않습니다.

같은 묶음과 대상으로 재시도하면 [LangSmith v2](https://docs.langchain.com/langsmith/smithdb-sdk-migration-query-runs)에서 프로젝트와 실행 ID를 지정해 최대 100개씩 조회합니다. 일치하는 기록은 건너뜁니다. 목록에 없으면 개별 조회로 404를 확인한 뒤 새 기록만 모아 전송합니다. 전송 후에는 조회로 저장 여부를 확인합니다.

| 메시지 | 확인할 내용 |
| --- | --- |
| `PROJECT_NOT_FOUND` | 해당 워크스페이스에서 대상 프로젝트가 보이는지 확인하세요. 기본 전송 명령은 프로젝트를 생성하지 않습니다. |
| `RUN_NOT_VISIBLE` | 전송 후 최대 7차례 조회해도 일부 기록이 보이지 않습니다. 이때 추가로 쓰지 않습니다. 잠시 후 같은 묶음으로 재시도하세요. |
| `RATE_LIMITED` | HTTP 429로 요청이 제한됐습니다. 조회는 서버가 안내한 대기 시간이 60초 이하일 때 한 번 재시도합니다. 안내가 없으면 30초를 기다립니다. 쓰기는 자동 반복하지 않습니다. |
| `RUN_MISMATCH` | 같은 ID의 원격 기록과 로컬 값이 다릅니다. 표시된 필드를 확인하세요. 원격 기록은 덮어쓰지 않습니다. |

실제 입력 원문, 파일명, 사용자 인증 정보, 모델 메시지와 자유문장은 자동 기록에 넣지 않습니다. 작업 DB와 원본, 미리보기 확인 파일 `.<묶음명>.langsmith.json`은 로컬에 보관합니다. 제출할 때는 검토한 자료만 별도 복사하세요. 공고를 감지한 Spring 작업과 실제 알림 전송은 Agent 실행 기록의 범위에 포함되지 않습니다.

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

### 판독이 불완전한 원문과 위치 대조

- HWP 표의 빈 행도 행 번호에 포함합니다. 이전 파서가 빈 행을 건너뛰어 위치가 달라졌다면 해당 블록의 내부 `previous_locator`에 옛 위치가 남습니다. **같은 원본과 이전 파서 사용을 확인한 경우에만** [위치 대조 함수](citations.py)의 `remap_previous_location(blocks, location, excerpt)`로 한 문서 안에서 대조합니다. 일치하는 블록이 하나이고 인용문이 확인될 때만 새 위치를 돌려줍니다. 저장된 인용을 자동으로 바꾸지 않습니다.
- HWPX의 누락된 구역, PDF에서 그린 이미지와 Form 내부의 이미지, DOCX의 판독할 수 없는 인라인 개체는 부분 판독 사유입니다. 읽을 수 있는 표지나 쪽 번호가 있어도 증빙 부재를 단정하지 않습니다.
- XLSX의 일반 숫자는 소수점 이하 여섯 자리에서 잘리지 않습니다. 백분율, 천 단위 구분, 소수 자릿수, 앞자리 0, 따옴표로 표시한 단위 등 단순한 서식을 처리합니다. 해석할 수 없는 복합 숫자 서식은 판독 공백으로 처리합니다. 서식과 셀 표시값을 모두 재현하는 기능은 지원하지 않습니다.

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

읽기 도구를 만들 때 `BIDPATCH_PAGE_BLOCKS`를 한 번 확인합니다. 기본값은 `30`이고 대용량 QA에는 `200`을 지정합니다. 예전 `CP9_HOSPITAL_PAGING=1`은 제거하고 `BIDPATCH_PAGE_BLOCKS=200`으로 바꿔 주세요. 이전 변수나 허용되지 않은 값이 있으면 조회를 시작하지 않습니다.

본문은 블록당 최대 4,000자, `read_document`의 JSON 응답은 최대 32,000자입니다. 문자 한도에 먼저 도달할 수 있으므로 문서별 `next_block`이 끝날 때까지 따라가거나 `list_documents`의 `page_starts`에 나온 모든 시작 위치를 읽습니다. 같은 페이지를 두 번 읽어도 누락한 페이지를 대신할 수 없습니다. 블록 ID는 읽는 순서나 페이지 크기에 따라 달라지지 않습니다. 인용은 전달된 한 블록 안의 연속된 구절이어야 하며, 분할 전 원문의 양쪽 경계에서 수량·규격·시각이 잘리지 않았는지도 검사합니다.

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
- 제출 마감이 명시되지 않은 서류의 `dueAt`은 `null`로 둡니다. 제출 일정과 무관한 내용 요건은 서류 근거로 판정합니다. 기한 준수나 증명서 유효성 등 시점이 판단에 필요한 요건에서는 기준일을 확인할 수 없으면 직접 확인을 요청합니다. 이미 저장된 체크리스트의 일정 확인 메모가 내용 요건에 섞여 있어도 같은 원칙을 적용합니다. 이 구분은 모델에 지시하고, 실제 인용·판독 누락·기한 충돌 검증은 기존대로 수행합니다.
- 최초·정정·제출본 검토에서 같은 시간 해석 함수를 사용합니다. 예를 들어 `14:00~16:00`의 마감은 16시입니다. 한국어 날짜·오전과 오후·시간 범위·초·명시된 시간대·표에 나뉜 날짜와 시각을 대조합니다. 날짜만 있는 경우 자정을 임의로 부여하지 않습니다. 공고에서 명시된 제출 대상과 시각을 확인할 수 있는데 시각이 유효하지 않으면 원문 확인을 요청하며 분석을 실패 처리합니다. 자연어로만 표현된 상대 일정이나 적용 대상 해석은 모델이 담당합니다.
- 직전 체크리스트가 `READY`이면 모든 이전 항목에 처리 결과가 필요합니다. `previousItemId`가 없는 새 항목은 `ADDED`나 `UPDATED`의 `newItemPositions`에 연결해야 합니다. 모델이 신규 요건을 변경 내역과 체크리스트 양쪽에서 모두 빠뜨리면 구조 검사만으로 발견하기 어렵습니다.
- 정정 이력의 `beforeEvidence`와 체크리스트 항목의 `evidence`를 각각 검증하고 보존합니다. 한 문장이 바뀐 조건과 유지된 조건을 함께 설명하면 양쪽에 같은 문장을 인용할 수 있습니다. 이력에만 있는 인용을 체크리스트에 자동으로 추가하지 않습니다.
- 서류 검토에는 기준 공고 버전 ID와 항목별 근거를 함께 제공합니다. 여러 버전의 근거가 섞이면 변경된 값은 최신 근거를 따르도록 지시하고, 최신 근거에 명시된 규격 버전과 서류별 마감을 별도로 대조합니다. 공식 입찰 마감만 바뀐 경우에는 이전에 확인된 제안서 제출 기한을 유지할 수 있습니다.
- 직전 체크리스트가 준비되지 않았고 부분 정정에서 유지된 조건을 다시 언급하지 않으면 해당 조건은 직전 공고의 근거만으로 유지할 수 있습니다. MySQL 서류 검토에서는 기준 버전과 다른 인용이 있을 때만 같은 공고의 직전 저장 버전과 해당 `READY` 항목들을 조회합니다.

## 업로드 서류 검토

로컬 검토 목록을 `BIDPATCH_REVIEW_MANIFEST`로 지정합니다. `reviews` 배열의 각 항목에는 검토 `id`, 기준 `checklist`, 검토에 고정된 `documents` 배열을 넣습니다. `checklist`에는 `id`, `noticeVersionId`, `status: READY`, `items`가 필요합니다. `items`는 제출 체크리스트 항목에 `id`가 붙은 형식입니다. 각 문서에는 원래 `id`, `file_name`, `storage_key`를 지정하고, 사용 가능한 경우 `content_sha256`을 넣을 수 있습니다. 파일은 `BIDPATCH_DOCUMENT_ROOT` 또는 검토 목록 파일의 상위 디렉터리를 기준으로 찾습니다. [테스트용 검토 목록 예시](tests/test_document_review.py)

이전 버전을 인용하는 로컬 검토에는 `reviews[].history.versions`를 추가합니다. 로컬 공고 원문 목록의 `versions`와 같은 형식으로 기준 버전과 동일 공고의 직전 저장 버전을 넣고, 직전 버전에 저장된 `READY` 체크리스트가 있으면 해당 버전의 `checklist`에 넣습니다. MySQL과 로컬 검토 모두 아래 두 경로로 근거를 확인합니다.

1. `previousItemId`로 연결된 직전 항목의 저장 근거와 버전·첨부·위치·발췌가 모두 같으면 승계 인용으로 인정합니다. 직전보다 오래된 인용은 이 경로로만 인정합니다.
2. 직전 원문을 직접 인용하면 해당 버전의 본문 또는 지정된 첨부를 파싱해 같은 위치에서 발췌를 확인합니다. 지정한 `previousItemId`가 직전 목록에 없거나 원문 대조에 필요한 자료가 없으면 검토를 거절합니다. 직전 체크리스트가 없는 부분 정정에서는 `previousItemId`를 비워 두고 직전 원문을 직접 인용할 수 있습니다.

설정을 마친 뒤 기존 접수 API에 검토 ID를 보냅니다. `reviewId`는 목록에 기록된 검토 ID로 바꿉니다. 접수 응답의 `Location`으로 결과를 조회합니다.

```sh
curl -i http://127.0.0.1:8000/internal/v1/analyses \
  -H "Authorization: Bearer $BIDPATCH_AGENT_SERVICE_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: analysis:document_review:rev_02:1' \
  -d '{"type":"DOCUMENT_REVIEW","reviewId":"rev_02"}'
```

지정된 파일 중 하나라도 읽을 수 없으면 검토 작업은 `FAILED`가 되고, 실패한 파일과 재업로드 사유가 표시됩니다. 공고의 조건이 적용되지 않는다는 근거가 서류에 있으면 해당 항목을 `SATISFIED`로 표시하고 이유를 설명합니다. Python은 저장된 요건 ID마다 검토 결과가 한 건씩 있는지 확인하고, 파일 내용이 완전히 같은 중복본을 제외합니다.

한 항목이라도 `SATISFIED`, `NEEDS_UPDATE`, `MISSING`이면 지정 서류의 모든 블록을 읽어야 합니다. 전부 `NEEDS_CONFIRMATION`이라면 기준 체크리스트와 지정된 서류의 원문을 한 블록 이상 읽어야 합니다. 조회가 부족하거나 위조 인용을 복구하지 못하면 검토 전체를 거절합니다.

같은 실적인지, 합산할 수 있는지, 표현이 달라도 요건을 충족하는지는 모델이 판단합니다. Python은 명시된 단일 규격의 버전이나 같은 업무·제출 방식의 마감일시를 대조합니다. 유효한 인용이 기준과 충돌하는 충족 판정이나, 인용하지 않은 서류까지 대조했을 때 서로 상충하는 판정은 해당 항목만 `NEEDS_CONFIRMATION`으로 바꾸고 확인할 위치를 안내합니다. 이 검사는 명시된 값과 범위에 한정되며 자유문장의 모순을 모두 판별할 수는 없습니다.

`MISSING`과 `NEEDS_UPDATE`는 다음 조치를 기록해야 합니다. 이미지 등 판독하지 못한 영역이 남으면 누락 판정을 `NEEDS_CONFIRMATION`으로 바꾸고 확인할 파일을 안내합니다. 판독이 중단된 구간을 인용한 충족·보완 판단도 확인 대상으로 돌리고 해당 위치를 안내합니다. 파일 안의 다른 정상 문단은 계속 검토할 수 있습니다. 내부 읽기 도구의 `partial` 표시는 인용문이나 Spring 응답에 추가하지 않습니다.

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

## 체크포인트 9 · 정정 초안과 저장 결과

다음 세 필드는 모델 초안과 로컬 검증에 사용합니다. Spring에는 기존 결과 형식으로 조립해 반환합니다.

| 초안 필드 | 검증 방식 |
| --- | --- |
| `deadlineBinding` | 항목의 업무·제출 방식과 마감 역할을 구분합니다. `scopeRefs`와 `timeRefs`는 그 항목의 근거 배열에서 1부터 세는 번호입니다. 공식 마감과 전자 가격입찰을 연결할 때도 업무와 시각의 인용을 대조합니다. 등록·방문 제출·협정서에는 각각의 기한이 적용됩니다. 내부 필드가 사라진 저장 결과도 원문 근거로 재검사합니다. |
| `carriedItems` | 유지할 요건은 읽은 직전 목록의 `previousItemId`와 최종 `position`만 보냅니다. 이전 요건의 내용과 근거를 복원한 뒤 누락·중복·수정·철회 관계를 확인합니다. 분할과 병합은 변경 내역에서 전후 요건을 연결합니다. |
| `emptyReason` | 요건이 하나도 없는 최초·정정 초안에는 이유와 최신 원문의 온전한 근거가 필요합니다. 요건이 있으면 `null`입니다. |

판독이 끊긴 곳에서만 가져온 수량이나 규격 숫자는 다른 정상 인용에서도 확인해야 합니다. 일반 문장의 의미와 의무 누락 여부를 이 검사만으로 보장할 수 없습니다. HWP의 빈 행을 포함해 좌표를 계산하므로 구버전에서 저장한 표 위치가 달라질 수 있습니다. 원본과 위치가 유일하게 대응하는지 별도 확인하세요. 저장된 데이터를 자동으로 바꾸지 않습니다.

가상 공고의 C01~C05 통합 기록은 Spring 시도 순서와 Agent 분석 ID를 대조합니다. 해당 시나리오에서는 변경된 요건 하나를 특정하고 C04·C05가 같은 요건과 같은 공고 근거를 검토했는지 확인합니다. 다른 항목의 충족으로 목표 요건을 통과시킬 수 없습니다. 이 가상 사례의 조건은 일반 공고 분석에 적용하지 않습니다.

## 비공개 검증 입력과 오프라인 재생

`validation.finished`와 `analysis.failed`에는 허용된 `reasonCode`와 해당 시 `position`(1부터), `index`(변경 배열의 0부터)를 기록합니다. 공개 기록의 인용 경로와 개수만으로는 원문이나 발췌의 일치 여부를 확인할 수 없어 집계에 `citationTextStatus=UNVERIFIED`로 표시합니다. `traceStatus=COMPLETE`인 실행도 검증 거절로 `jobStatus=FAILED`일 수 있습니다. 새 기록의 `input.loaded.readPolicy=ALL_DECISIVE_V2`는 충족·보완·누락 판정 모두에 전체 조회를 요구합니다. 이 필드가 없는 종전 기록은 생성 당시 규칙으로 읽습니다.

로컬 QA에서만 `BIDPATCH_VALIDATION_CAPTURE=1`로 켭니다. 기본값은 꺼짐입니다. `BIDPATCH_VALIDATION_RUN_ID`로 UUID를 주면 같은 실행의 작업들을 묶습니다. 생략하면 작업별 UUID가 생깁니다. 아래 명령은 저장소 루트에서 가상 사례 A~E를 생성한 뒤 A의 최종 검증을 재생합니다. 실제 API 키가 필요하지 않습니다.

```sh
run_id=$(agent/.venv/bin/python -c 'import uuid; print(uuid.uuid4())')
qa="agent/.local/demo-$run_id"
BIDPATCH_VALIDATION_CAPTURE=1 BIDPATCH_VALIDATION_RUN_ID="$run_id" \
  agent/.venv/bin/python -m agent.trace_demo --out "$qa"
job_id=$(agent/.venv/bin/python -c 'import json,sys; print(next(r["analysisId"] for r in json.load(open(sys.argv[1]))["cases"] if r["caseId"]=="A"))' "$qa/cases.json")
capture="agent/.local/validation-replay/$run_id/$job_id/manifest.json"
agent/.venv/bin/python -m agent.validation_replay --manifest "$capture" --out "$qa/replay-A"
```

- 최종 검증 직전의 입력을 기본으로 사용합니다. `--stage draft`를 붙이면 초안의 조회 범위와 인용 복원부터 재실행합니다. 교정이 필요한데 저장된 응답이 없으면 `REPAIR_REQUIRED`로 중단합니다. 모델·교정 API·작업 DB·메일·LangSmith를 호출하지 않습니다.
- 검증 시 사용한 원본 파일과 로컬 입력 목록을 보존하세요. 원본 파일을 옮겼다면 `--document-root`로 새 저장소를 지정합니다. MySQL에서 읽은 이전 또는 검토 기준 체크리스트는 해당 시점의 `StoredChecklist` JSON을 `--checklist`로 제공합니다. 해시와 근거 소유자를 대조합니다. `--result`에는 별도로 검사할 공개 분석 결과 객체의 JSON을 지정합니다. 인용 위치나 발췌 한 곳만 달라져도 전체 응답 해시가 달라집니다.
- 매번 원본 기록과 분리된 새 폴더에 `summary.json`, `cases.jsonl`, `report.md`를 남깁니다. `PASS`(0)는 기록된 결과와 재생 판정이 일치했다는 뜻으로, 같은 사유로 다시 거절된 경우도 포함합니다. `FAIL`(1)은 판정 또는 결과 불일치, `UNVERIFIED`(2)는 자료 누락·해시 불일치 등으로 재현할 수 없는 경우입니다. 새 규칙으로 재평가할 때는 두 검증기 버전도 확인합니다.
- 캡처에는 원본 해시, 저장 키, 블록 구간과 판독 공백, 인용 참조, 검증용 구조화 입력과 상세 비교가 포함됩니다. 대화·프롬프트·원본 파일을 복제하지 않습니다. 거절된 인용과 모델 작성 문구에는 민감한 내용이 남을 수 있습니다. 캡처와 재생 결과는 개인용 폴더(0700)와 파일(0600)로 관리하고 공개 묶음에 넣지 마세요. 캡처를 켠 다음 작업에서 7일이 지난 캡처 파일만 정리합니다. 재생 결과와 보관한 원본은 자동 삭제 대상이 아닙니다.
