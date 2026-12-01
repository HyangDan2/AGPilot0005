# 플랫폼 지원 매트릭스 (WO-R3.1)

"검증"은 그 플랫폼에서 실제로 기동하고 회귀를 실행했다는 뜻입니다. 실행하지 않은 플랫폼은 지원한다고 쓰지 않습니다.

| 기능 | Linux ARM64 (Pi 5, Debian 12) | macOS ARM64 (개발 Mac) | Linux x86_64 | Windows |
|---|---|---|---|---|
| AGCore 기동·회귀 | **검증**: 1036 passed, 0 failed (QA 계정, bwrap) | **검증**: 1017 passed, 23 failed (macOS 전용, 아래) | 미검증 (가용 호스트 없음) | 미검증 |
| AGTools 기동·회귀 | **검증** | **검증**: 165 passed | 미검증 | 미검증 |
| Gateway 기동·회귀 | **검증** | **검증**: 91 passed, 2 failed (macOS UDS 권한 테스트) | 미검증 | 미검증 |
| 실모델 통합 (AGCore+AGTools+Gateway) | **검증**: R31 qualification, WO-UAT-01 live UAT | 부분 (AGTools 실엔진 lifecycle 테스트) | 미검증 | 미검증 |
| Office 엔진 (DOCX/XLSX/PPTX) | **검증** (실엔진) | **검증** (실엔진) | 미검증 | 미검증 |
| Vision (Gateway 경유) | **검증** (QA Route, 실모델) | 미검증 | 미검증 | 미검증 |
| OCR | **불가**: tesseract 미설치 → `ocr: unavailable`로 보고 | 불가 (동일) | 미검증 | 미검증 |
| MCP stdio 샌드박스 | **검증**: bwrap (읽기 제한, 네트워크 차단, PID 네임스페이스) | sandbox-exec로 읽기 제한 감지. 일부 테스트가 macOS에서 실패(아래) | bwrap 있으면 동일 동작 예상 (미검증) | **미지원**: 읽기를 제한하는 샌드박스 없음 → stdio MCP는 fail-closed로 거부 |
| MCP Streamable HTTP | **검증** (테스트 서버) | **검증** | 미검증 | 미검증 |
| Gateway Unix 소켓 전송 | **검증** | **검증** | 예상 동작 | **미지원**: AF_UNIX 의존. Windows는 TCP 전송 필요(엔진 코드 변경 없이 Gateway를 TCP로 기동) — 미검증 |
| Workspace zero-copy 폴더 | **검증** | **검증** | 미검증 | 경로 규칙(드라이브 문자) 미검증 |

## macOS 전용 실패 23건 (분류 완료, Backlog)

- MCP stdio 실서버 테스트: macOS `sandbox-exec` 프로파일에서 venv 인터프리터 실행이 막힘(호스트 차이, Linux bwrap에서는 통과).
- `test_the_bare_name_really_resolves_inside_a_trusted_directory`: Homebrew `python` → `python3.13` 심볼릭 링크가 신뢰 디렉터리 밖으로 해석됨.
- Gateway UDS 권한 테스트 2건: macOS 소켓 모드 의미 차이.

Pi(Linux ARM64)에서는 0건입니다. 이전에 남아 있던 Pi 실패 12건은 분류해 해결했습니다(`QUALIFICATION_REPORT.md` §3).

## Desktop(R4) 조립 시 주의

- Windows에서는 stdio MCP를 쓸 수 없습니다(샌드박스 없음 → 엔진이 거부). HTTP MCP만 가능합니다.
- Linux 전용 기능(bwrap 샌드박스, Unix 소켓)을 Windows에서 지원하는 것처럼 표시하지 않습니다.
