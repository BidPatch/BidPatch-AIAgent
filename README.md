# BidPatch AI Agent

공공 IT 입찰 담당자가 공고를 추적하면 Deep Agents가 최초 요건을 정리하고, 정정 전후의 문서와 기존 제안서를 검토합니다. Spring은 제출 이력에 따라 마감 알림을 처리합니다. 정정 후 자동 검토에서 보완할 항목이 발견되면 이메일 수신을 켠 사용자의 인증된 주소로 Spring이 안내를 보냅니다.

## 1A · 키 없이 실행

저장소 루트에서 Python 3.12와 가상환경으로 시작합니다. 의존성 설치에는 인터넷이 필요합니다.

```sh
python3.12 -m venv agent/.venv
agent/.venv/bin/python -m pip install -r agent/requirements.txt
agent/.venv/bin/python -m agent.cp9 replay
```

마지막 줄에 표시된 `execution-records/index.md`를 엽니다. 설치 후 마지막 명령 한 줄로 다시 실행할 수 있습니다. 매번 새 폴더를 만들며 기존 결과는 유지합니다. 모의 응답으로 FastAPI, 작업 저장, Deep Agents의 읽기 도구, 파서와 인용 검증을 통과해야 성공합니다. 이 경로에서 OpenAI와 LangSmith로 요청을 보내지 않습니다.

| 사례 | 기대 관측 |
|---|---|
| A · 최초 공고 | 기술제안서를 제출 단위로 추출 |
| B · 정정 | 5.1항에 무상 시정 조건이 추가되고 이전 요건과 연결 |
| C · 기존 문서 | 비용 조건을 확인할 수 없어 보완 제안 |
| D · 보완 문서 | 무상 조건을 명시해 충족 |
| E · 일부 판독 불가 | 가려진 문구를 단정하지 않고 직접 확인으로 변경 |
| S04 · 중복 | 동일 요청은 분석 ID 재사용, 동일 키와 다른 본문은 409, 전체 분석 5건 |
| S05 · 보류 | E의 판정 변경 횟수와 원인 확인 |

1A는 [직접 작성한 DOCX 예제](agent/examples/cp8/README.md)를 만듭니다. 각 분석은 명시적으로 요청합니다. 자동 검토 예약과 사용자별 메일 발송·생략은 Server의 `./gradlew cp9Replay`에서 모의 발송기로 확인합니다. 이때는 [같은 조항의 PDF](agent/examples/cp9/fixtures.py)를 사용합니다. 테스트용 PDF 4개는 Server 저장소에 있습니다.

## 선택형 실모델 통합

Server와 이 저장소를 나란히 두고 Server의 `docs/cp9.md`를 따르세요. 명시적으로 시작한 유료 실행은 전용 MySQL 읽기 뷰와 임시 원본 저장소, 별도 작업 DB를 연결합니다. 외부 메일은 차단합니다. 일반 서비스의 `unknown` 실행을 실모델 사례로 변경하지 않습니다. 모델별 요금·처리 시간과 판정은 달라질 수 있습니다. 원문 OCR, 실제 투찰 및 제3자에게 서류 전달은 지원 범위 밖입니다.

- [운영 설정과 내부 API, 모델 선택, 추적 및 LangSmith 전송](agent/README.md)
- [제출 전 점검](agent/examples/cp9/README.md)
- 테스트는 `agent/.venv/bin/python -m unittest discover -s agent/tests`로 실행합니다.
