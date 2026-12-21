# CP9 실행 기록

모의 실행의 문자 판독과 제안서 변경은 Agent가 확인합니다. 제출 이력에 따른 마감 안내, 정정 후 보완 안내 자동 발송, 같은 정정을 다시 확인하는 시나리오는 Spring에서 실행합니다. 두 실행의 ID를 분리합니다.

실모델 검증에는 Spring의 `Cp9Case`가 생성한 비공개 대조표가 필요합니다. 이전 버전의 서버가 만든 분석 ID만으로는 검증할 수 없습니다. 실행 전 양쪽 저장소의 버전을 확인하세요.

## 출력과 공개 범위

- `python -m agent.cp9 replay`는 새 `agent/.local/cp9-.../`를 만들고 A~E의 관측값, 중복 응답, 실행 수, 보류 조정 및 모든 요약 링크를 검사합니다.
- `execution-records/`에는 검토를 마친 가상 예제의 인용과 비식별 추적이 포함됩니다. 공유 전 파일 내용을 한 번 더 확인합니다. 상위 폴더에는 비공개 작업 DB와 원본이 있습니다.
- Server의 1B 결과는 해당 실행 폴더의 `index.md`에서 바로 확인할 수 있습니다. 필요하면 이 저장소에서 `python -m agent.cp9 index --spring ../BidPatch-Server/build/reports/cp9/<runId>`로 같은 실행 폴더에 색인을 만듭니다. 기존 색인은 덮어쓰지 않습니다.
- 2단계가 성공하면 같은 명령을 Gradle이 호출합니다. C01은 최초 체크리스트, C02는 기존 PDF의 수동 검토, C03은 정정 비교, C04는 자동 검토, C05는 교체한 PDF의 수동 검토입니다. 동일 실행의 다섯 분석이 `mysql`, `real`, `SUCCEEDED`, `COMPLETE`이고 모델 및 도구 호출이 관측되어야 합니다.
- Spring이 처리한 무변경·제출·메일 발송 사건에 새 Agent 분석 ID를 배정하지 않습니다. 원격 확인은 기본적으로 꺼져 있습니다. LangSmith 전송이 필요하면 [전송 전 점검](../../README.md)의 절차에 따라 검토된 Agent 묶음만 선택하고 재조회까지 성공한 결과만 별도 첨부합니다. MySQL 입력에는 예제 전용 원문 출력 옵션을 쓰지 않습니다.

## Spring 기록 버전

`index`는 `summary.json`과 `decisions.jsonl`의 모든 사건이 같은 실행과 버전에 속하는지 확인합니다. 원본 버전은 `execution-records/index.md` 제목과 `index.json`의 `springSchemaVersion`에 표시합니다. 색인 자체의 `schemaVersion`은 1입니다.

| Spring 기록 | 요약의 `schemaVersion` | 모든 사건의 `schemaVersion` | `spring-fixture` 19건 중 S08 네 건 |
|---|---|---|---|
| v1 · 과거 기록 전용 | 필드 없음 | 정수 1 | `APPROVE`, `REJECT`, `CANCEL`, `CONFLICT` |
| v2 · 자동 발송 검증 | 정수 2 | 정수 2 | `AUTO_SENT`, `OPT_OUT`, `STALE_REVIEW`, `DEDUPLICATED` |

자동 발송을 확인할 때는 새 실행 ID로 만든 v2 모의 기록을 사용합니다. S08에서는 승인 요청 없이 한 통이 발송되는지, 수신을 껐다 켜거나 서류가 교체되면 발송이 생략되는지, 같은 이벤트가 반복돼도 인앱 알림과 메일이 각각 하나인지 확인합니다. v1 결과는 그대로 보존합니다.

두 버전의 `full-real`에는 S08이 없습니다. 일곱 사건과 C01~C05의 연결을 검사합니다. 저장소 루트에서 `python -B -m unittest agent.tests.test_cp9`를 실행하면 외부 모델 호출 없이 두 버전의 색인 검증을 테스트할 수 있습니다.

## 판정 확인

동일한 가상 공고 000→001에서 변경 전후 인용과 이전 요건 연결을 확인합니다. 001의 핵심 조건은 ‘무상으로’입니다. C의 해당 항목은 실제 제안서 문구와 함께 보완 방향이 있어야 하고, D에서는 같은 항목의 무상 시정 약속이 확인되어야 합니다. 실모델이 기대와 다르게 판단하거나 시간이 초과되면 실패한 실행으로 남기고 맹목적으로 다시 호출하지 않습니다.

PDF 재생성은 저장소 루트에서 `python -m agent.examples.cp9.fixtures <새-디렉터리>`로 가능합니다. 출력 파일은 000.pdf, 001.pdf, C.pdf, D.pdf입니다. 금액 조건을 가린 E는 1A의 DOCX 전용입니다.
