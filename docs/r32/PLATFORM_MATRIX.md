# 플랫폼 지원 매트릭스 (WO-R3.2)

"검증"은 그 플랫폼에서 실제로 기동해 회귀와 통합 검증을 실행했다는 뜻입니다. 결과는 `evidence/`의 JUnit 집계(`gate-*.json`)와 통합 검증 JSON(`portable-*.json`)에 있습니다. 모든 행의 기준 형상은 `RELEASE_MANIFEST.json`의 코드 SHA입니다.

| 기능 | Linux ARM64 (Pi 5) | macOS ARM64 | Linux x86_64 (GitHub Actions) | Windows x86_64 (GitHub Actions) |
|---|---|---|---|---|
| AGCore 회귀 | **검증** 1053 passed, 0 failed | **검증** 1053 passed, 0 failed | **검증** 1053 passed, 0 failed | **검증** 1043 passed, 0 failed (179 skipped: stdio MCP·POSIX 전용 포함) |
| AGTools 회귀 | **검증** 170 passed, 0 failed | **검증** 172 passed, 0 failed (+ 한국어 OCR 5/5) | **검증** 170 passed, 0 failed | **검증** 170 passed, 0 failed |
| Gateway 회귀 | **검증** 97 passed, 0 failed | **검증** 95 passed, 0 failed | **검증** 95 passed, 0 failed | **검증** 89 passed, 0 failed (UDS·POSIX 권한 테스트 제외) |
| 세 엔진 독립 기동 (uvicorn, loopback TCP) | 검증 (QA 스택) | **검증** P1 | **검증** P1 | **검증** P1 |
| HTTP 전송 (AGCore→Gateway, AGTools→Gateway) | UDS로 운영, HTTP는 QA 중계 | **검증** P2 | **검증** P2 | **검증** P2 |
| Workspace 파일 왕복 (한글 경로 포함) | 검증 | **검증** P3 | **검증** P3 | **검증** P3 |
| RAG keyword/vector/hybrid + 쪽·시트 Locator | 검증 (R3.1 실모델) | **검증** P4 | **검증** P4 | **검증** P4 |
| Office 생성·수정 (에이전트 도구, 독립 재열기) | 검증 (R3.1 실모델) | **검증** P5 | **검증** P5 | **검증** P5 |
| BYOK 모델 연결 (custom engine, 사용자 키) | 실모델은 운영 Provider(NVIDIA) | **검증** P2/P4/P5 | **검증** P2/P4/P5 | **검증** P2/P4/P5 |
| 재시작 후 상태 유지 | 검증 (UAT-09) | **검증** P6 | **검증** P6 | **검증** P6 |
| OCR (Tesseract, kor+eng) | **불가**: 호스트에 tesseract 없음 → `ocr: unavailable` | **검증** P7 + 테스트 5/5 | **검증** P7 + 테스트 5/5 | 미검증 (Tesseract 미설치 러너) |
| 실모델 Workflow (계획·실행·승인·재시작·재개·Recovery) | **검증** W1~W5 (QA Route) | — | — | — |
| UAT-09 (미독 페이지가 남은 문서, 재시작 후 이어 읽기) | **검증** (QA Route) | — | — | — |
| stdio MCP 샌드박스 | **검증** bwrap | **검증** sandbox-exec (읽기·네트워크 차단 실측) | bwrap 있으면 동일 | **미지원 (fail-closed)**: 개발용 opt-in도 거부 |
| MCP Streamable HTTP | 검증 | 검증 | 검증 | 검증 |
| Gateway Unix 소켓 | 검증 (운영) | 검증 (경로 104바이트 제한) | 검증 | **미지원**: TCP로 기동 |
| Gateway 파일 잠금 | flock | flock | flock | msvcrt (R3.2에서 추가) |

P1~P7: `tests/portable/run_portable_qualification.py`. W1~W5: `tests/uat_live/run_workflow_live.py`. UAT-09: `tests/uat_live/run_uat09_live.py`.

## BYOK 검증 범위

Linux x86_64·Windows·macOS에서 Gateway → Provider 구간은 사용자 키 방식(custom engine, 키는 Gateway 개인 키 저장소)으로 실제 HTTP 호출됩니다. 끝단 Provider는 OpenAI 호환 스크립트 Provider이며, 받은 Bearer 키와 모델 이름을 기록해 Gateway가 사용자 키를 썼음을 확인했습니다(`provider_got_byok_key`). 이 환경에는 외부 Provider 키가 없어 상용 모델 호출은 하지 않았습니다. 실모델 호출은 Pi의 Beta/QA Route로 검증했습니다. 같은 러너는 `--provider-url/--provider-model/--provider-key-env`로 실제 Provider에 연결해 실행할 수 있습니다.

## Windows

- stdio MCP는 지원하지 않습니다. 읽기를 제한하는 샌드박스와 POSIX 프로세스 그룹이 없어 개발용 opt-in(`allow_unsandboxed_stdio`, `AGCORE_MCP_STDIO_ALLOW_UNSANDBOXED`)도 거부합니다(`mcp_sandbox_unavailable`). HTTP MCP는 사용할 수 있습니다.
- Gateway는 TCP로 기동합니다. 키 파일 보호는 POSIX 권한 비트가 아니라 사용자 프로필 디렉터리 ACL에 의존합니다.
- `tzdata` 패키지가 필요합니다(requirements와 lock에 포함).
