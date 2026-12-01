# WO-R3.2 — 공통 Upstream 기준 형상 검증 보고서

기준: R3.1(`docs/r31/RELEASE_MANIFEST.json`) → 최종 형상 `RELEASE_MANIFEST.json`. 브랜치 `feature/wo-r32` (AGPilot0005/0006/0010). main 병합과 운영 배포는 하지 않았습니다.

## 1. 결과 요약

| 항목 | 결과 | 근거 |
|---|---|---|
| 1. `hd2ai-admin` 기본값 의존 제거 | **종결** | Route·기본 서비스·첫 기동 도구 정책 바인딩·임베딩 Route 기본값 제거. 테스트는 Fixture `agcore-test` 주입. 빈 환경 기동을 별도 프로세스로 검증(`test_r32_route_defaults.py`) |
| 2. macOS 실패 23+2건 | **종결 (0건)** | 실결함 2건 교정: Python 3.13 실행 파일 거부(허용 목록이 3.11/3.12 고정), sandbox-exec 프로파일이 모든 Python 자식 종료(루트·기반 lib 읽기 불가). 실제 샌드박스 자식이 저장소·비밀 파일·네트워크에 접근 못 함을 실측. 나머지는 테스트 전제(PID 네임스페이스, `/tmp`·`/etc` 실경로, UDS 경로 길이) 분리 |
| 3. Windows·Linux x86_64 | **종결** | 세 엔진 회귀 0 failed, 통합 검증 P1~P6 PASS(독립 기동, HTTP, Workspace, RAG, Office, BYOK, 재시작). Windows 실결함 6건 교정(§2) |
| 4. 실모델 Workflow | **종결** | Pi QA Route W1~W5 PASS: 실모델 계획 → 모델 계획 실행(승인 1회) → 승인 대기 중 재시작 후 유지 → AGTools 정지 중 부수효과 시간 초과 시 자동 재시도 없이 `recovery_required` → 사람 `retry` 후 완료·덱 재열기. 실모델 결함 3건 교정(§2) |
| 5. OCR | **종결 (macOS·Linux x86_64)** | 한국어·영어 스캔 PDF: 색인 `text_index=ready`, keyword·hybrid(한국어) 검색이 스캔 쪽(2쪽)을 가리킴, 에이전트 정독이 OCR 본문 반환(P7). AGTools OCR 테스트 5/5(kor+eng). 운영 Pi는 tesseract 미설치 |
| 6. UAT-09 | **종결** | 24쪽 문서: 1턴 1쪽만 읽음 → AGCore 재시작 → "계속" 2쪽 → "계속" 3쪽. 지어낸 검증 코드 0 |
| 최종 회귀·Gate | **PASS** | §3 |

## 2. 이번에 발견해 교정한 결함

| 발견 위치 | 결함 | 교정 |
|---|---|---|
| macOS | MCP 실행 파일 허용 목록이 python3.11/3.12 고정 → 3.13 거부 | `python3.N`을 python/python3 허용 시 수용, Windows `.exe` 처리 |
| macOS | sandbox-exec 프로파일에서 모든 Python 자식 SIGABRT | 루트 디렉터리 항목·인터프리터 기반 `lib`·작업 디렉터리 읽기 허용(그 외 차단 유지, 실측 테스트) |
| 통합 검증 | 한글 파일명 다운로드 500 (latin-1 헤더) | RFC 6266/5987 `Content-Disposition` |
| 통합 검증 | Gateway Ollama 기본값이 HD2Lab LAN 주소(그 외 환경에서 import 실패) | 기본값 제거, 미설정 시 `local_engine_not_configured` |
| Windows | Gateway가 `fcntl`을 무조건 import → 기동 불가 | Windows는 `msvcrt` 잠금 |
| Windows | `Asia/Seoul` 시간대 없음(AGTools import 실패, AGCore 날짜 도구) | `tzdata` 의존성(requirements·lock) |
| Windows | DOCX→Markdown 업로드가 항상 422 (열린 임시 파일 재열기 불가) | 임시 디렉터리 사용 |
| Windows | MCP 명령의 Windows 경로가 POSIX `shlex`로 훼손 | OS별 분리, `python`→`python.exe` 해석 |
| Windows | 규칙 출처 경로가 `\`로 보고 | POSIX 경로로 통일 |
| Windows | stdio 개발용 opt-in이 POSIX 프로세스 그룹 호출에서 실패 | Windows는 opt-in 포함 거부(fail-closed 유지) |
| OCR | 업로드(색인) 파이프라인에 OCR 없음 → 스캔 PDF 색인 불가 | 텍스트 층 없는 쪽 OCR, 쪽 번호 유지 |
| OCR | 리더 OCR이 Vision 모델이 있을 때만 실행 | OCR 우선, Vision은 이미지 요청 시 대체 경로 |
| OCR | 한국어 줄 누락(자동 분할), 음절마다 공백("처 리 량") | `--psm 4`, `preserve_interword_spaces=1` |
| 실모델 Workflow | `override` Route가 Planner system 메시지를 버려 모델이 계획 대신 도구 호출 1개 반환 | 계획 계약을 `task_instructions`로 전달(거부 시 system 메시지) |
| 실모델 Workflow | 카탈로그에 파라미터 정보가 없어 모델이 없는 인자(`document_filter`) 생성 | Office 어댑터 시그니처에서 필수·선택 파라미터 제공 |
| 실모델 Workflow | 결정적 체인의 검색 단계에 query 없음 → `missing_parameter` | `$request.query` 기본 바인딩 |
| CI | 개별 엔진 실패가 job 성공으로 가려짐 | 최종 `gate` job이 모든 JUnit·검증 JSON을 집계해 실패 시 Gate 실패 |

## 3. 최종 회귀 (최종 코드 SHA)

| 환경 | AGCore | AGTools | Gateway | 통합 검증 | 증거 |
|---|---|---|---|---|---|
| Pi 5, Linux aarch64, QA 계정, bwrap | 1053 passed, 0 failed | 170 passed, 0 failed | 97 passed, 0 failed | Workflow W1~W5, UAT-09 PASS | `gate-pi.json`, `pi-r32-workflow.json`, `pi-r32-uat09.json` |
| macOS arm64 | 1053 passed, 0 failed | 172 passed, 0 failed + OCR kor 5/5 | 95 passed, 0 failed | P1~P7 PASS (kor+eng OCR) | `gate-mac.json`, `portable-mac-kor-eng.json` |
| Linux x86_64 (GitHub Actions, Python 3.12) | 1053 passed, 0 failed | 170 passed, 0 failed + OCR kor 5/5 | 95 passed, 0 failed | P1~P6 PASS, OCR job P1~P7 PASS | `gate-ci-linux-windows.json`, `portable-linux-x86_64.json`, `portable-ocr-linux-kor-eng.json` |
| Windows Server 2025 x86_64 (GitHub Actions, Python 3.12) | 1043 passed, 0 failed | 170 passed, 0 failed | 89 passed, 0 failed | P1~P6 PASS | `gate-ci-linux-windows.json`, `portable-windows.json` |

CI: `HyangDan2/AGPilot0010` Actions run 46608122776 (workflow `portable-qualification`, gate **PASS**), 세 저장소 모두 최종 코드 SHA로 checkout(`platform.json`의 revisions 확인). 건너뛴 테스트는 플랫폼에 해당 기능이 없는 경우(Windows stdio MCP·UDS·POSIX 권한, 실서버 qualification 스택)이며 실패로 바꾸지 않았습니다.

## 4. 미검증·외부 의존

`KNOWN_LIMITATIONS.md`: Windows OCR, 운영 Pi OCR, 상용 BYOK Provider 키, 운영 Beta Route에서의 Workflow(QA Route로 수행).
