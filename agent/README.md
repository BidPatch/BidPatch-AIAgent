# BidPatch 정정공고 분석

FastAPI는 Spring에서 ID 기반 분석 요청을 접수하고 결과 조회를 제공합니다. `REVISION`은 로컬 원문 목록에서 지정된 공고 두 버전을 조회해 PDF·DOCX 원문을 읽고, 변경점·최신 제출 체크리스트·제출 단위를 생성합니다.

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

작업 상태는 FastAPI 전용 SQLite에 저장합니다. 기본 파일은 `agent/.local/analyses.sqlite3`이며 `BIDPATCH_AGENT_JOB_DB`로 변경할 수 있습니다. 재시작 시 대기 작업을 이어서 실행합니다. 프로세스가 종료될 때 실행 중이던 작업은 Spring의 시도 만료·재접수 정책으로 처리합니다.

## 공고 원문 입력

[유네스코 원문 목록](examples/unesco-files.json)은 이 작업공간에 보관된 최초·정정 공고 여섯 파일을 가리킵니다. 다른 환경에서는 `BIDPATCH_DOCUMENT_ROOT`를 원문 목록의 `storage_key` 경로들이 들어 있는 디렉터리로 지정합니다. 생략하면 원문 목록 파일의 상위 디렉터리를 사용합니다.

원문 목록의 `versions` 배열에는 `id`, `notice_number`, `version_number`, `official_revision`, `body`, `attachments`를 넣습니다. 본문과 각 첨부에 `id`, `file_name`, `storage_key`를 지정하고, 보관 파일을 대조할 수 있도록 `content_sha256`을 함께 넣을 수 있습니다. `REVISION`은 같은 공고의 연속된 저장 순번을 비교합니다. 공식 차수와 저장 순번은 별도로 취급합니다.

PDF는 페이지별 텍스트를, DOCX는 본문 문단과 표 행을 위치와 함께 추출합니다. 파일 누락·해시 불일치·미지원 형식·추출 가능한 본문이 없는 경우 작업을 `FAILED`로 기록합니다. OCR과 HWP/HWPX는 현재 지원 범위 밖입니다.

실제 공유 DB·파일 저장소 연동은 팀의 저장 경로 계약에 맞춰 붙일 단계입니다. `INITIAL_CHECKLIST`와 `DOCUMENT_REVIEW`는 현재 접수·조회 형식까지 제공하며, 로컬 실행 시 입력이 연결되기 전에는 `INPUT_SOURCE_NOT_CONFIGURED`가 반환됩니다.

## 기존 로컬 분석과 테스트

이전 동기 `POST /analyze`와 CLI는 기존 공고 쌍과 선택적 제출본을 처리합니다. `--show-prompt`로 모델 호출 없이 프롬프트를 확인할 수 있습니다. 비동기 API에서 이미 추출된 예제 블록을 사용하려면 `BIDPATCH_NOTICE_MANIFEST`를 해제한 뒤 `BIDPATCH_REVISION_FIXTURE=agent/examples/notice-change.json`을 설정하고 `nv_01`, `nv_02`를 요청합니다.

```sh
agent/.venv/bin/python -m agent agent/examples/notice-change.json --show-prompt
agent/.venv/bin/python -m agent agent/examples/notice-change.json
agent/.venv/bin/python -m unittest discover -s agent/tests -v
```
