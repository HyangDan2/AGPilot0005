# WO-R3.1 — Upstream Engine Hardening & Release Qualification 보고서

기준: 운영 AGCore `ce79c08`, AGTools `efb25d1`, HD2AI Beta `2026.12.01.1` → 최종 형상은 `RELEASE_MANIFEST.json`.
브랜치 `feature/wo-r31`(AGPilot0005/0006/0010/0011). main 병합과 운영 배포는 하지 않았습니다.

## 1. 결과 요약

| WO | 결과 | 핵심 근거 |
|---|---|---|
| WO-01 Knowledge | **종결** | XLSX·이미지를 기존 AGTools 파서로 색인(새 파서 없음). 파일 capability 5종 분리, 정상 파일은 `SKIPPED`(FAILED 아님). keyword/vector/hybrid 실검색·한영·쪽/시트 Locator(R31-01~03 PASS). 운영 UAT 검색 실패 원인 = **도구 계약**(search_text가 PDF를 조용히 건너뜀) → 색인 텍스트 검색 + `skipped_files`/`not_searched` |
| WO-02 Office Fidelity | **종결(지원 범위 내)** | 실엔진에서 결함 2건 발견·교정: PPTX 제목이 서로 덮어씀(첫 슬라이드 소실), XLSX 시트 이름 무시. 보존성 테스트: DOCX(머리글·바닥글·섹션·표·이미지·스타일), XLSX(수식·서식·병합·이름·차트·다른 시트), PPTX(노트·표·이미지·레이아웃). 실모델 R31-05/06 PASS(원본 보존, 수식 유지, 재읽기) |
| WO-03 Tool Reliability | **종결** | 경로 계약 통일(`/a.pdf` 허용), 구조화 오류(엔진 거부·내부 오류를 `saved:false`+사유로), 실패 호출이 트레이스에 `completed`로 기록되던 결함 교정, 런타임 거짓 저장 주장 정정(`unverified_save_claim`), 편집 연산 스키마 명시 |
| WO-04 Artifact Lifecycle | **종결** | 생성→검증(재파싱)→원자적 저장→재읽기 해시 확인→색인→결과. DOCX/XLSX/PPTX 공통. 덮어쓰기 승인, Revision 충돌, 임시 문서 정리, 텍스트 도구로 Office 생성 차단. 실모델 R31-04 PASS(탐색기 노출·독립 재열기) |
| WO-05 Vision & OCR | **Vision 종결 / OCR 환경 불가** | 워크스페이스 이미지·PDF 페이지 Vision 실모델 PASS(R31-07). Vision 미구성 시 정직 보고(Route 기본값 제거). OCR: tesseract 없는 호스트라 `ocr: unavailable`로 표시, 위치 연결은 미검증(Known Limitations) |
| WO-06 Multi-turn | **종결** | 본문을 실제로 바꾼 PDF로 Revision 갱신 후 새 값 재읽기 PASS(R31-08). WO-UAT-01 실모델 UAT 재실행(§4) |
| WO-07 Extensibility | **종결** | Pi 호스트 전제 실패 12건 분류: **실결함 5건**(샌드박스가 MCP 서버 스크립트를 노출하지 않아 bwrap 호스트에서 모든 stdio MCP가 exit 2) 교정, 호스트별 기대값 분리 6건, 저장소 간 의존 1건. Pi 실패 12→0 |
| WO-08 Runtime & Gateway | **Known defects 종결** | Gateway 정책 파일 소유권·권한 보존(신규 부속 파일 포함), 신규 설치에서 `hd2ai-admin` 부활 방지(기존 설치 이관은 유지). Mock 유입 차단·내부 URL 비노출은 R3에서 종결된 상태 유지(회귀 통과) |
| WO-09 Portability | **종결(검증 가능한 범위)** | `AGCORE_STATE_DIR` 하나로 상태 경로 이동. AGTools 하드코딩 서비스 토큰 제거(**보안 결함**: 미설정 시 소스에 적힌 토큰으로 인증되던 것 → fail-closed). 폐기 Route 기본값 제거. `data/trajectory.db` 추적 제외. 의존성 락. 설정 표면 169개 문서화 |
| WO-10 Qualification | **아래 §3~§5** | 실제 AGCore·AGTools·Gateway·실모델 |

## 2. 실모델에서만 드러난 결함 (교정 완료)

| 발견 | 실측 | 교정 |
|---|---|---|
| 편집 도구가 실제 엔진에서 매번 실패 | 모델이 연산을 `{"kind": ...}`로 보냄(블록 형식 혼동), 트레이스는 `completed` | 연산 스키마 명시, `kind→op` 정규화, 실패를 `failed`+사유로 기록 |
| 편집 실패 후 읽은 텍스트로 통합문서 재작성 | 수식이 `"=B2/C2 -> ∅"` 문자열, 숫자가 텍스트, 시트명 소실 | `use_update_document`로 거부, XLSX 숫자형 문자열은 숫자로 |
| 재작성 거부 후 텍스트로 `.xlsx` 작성 | ZIP이 아닌 파일 생성 | `binary_format_requires_document_tool`로 거부 |
| PPTX 두 번째 제목이 첫 제목을 덮어씀 | 2장 요청 → 1장, 첫 제목 소실 | 1단계 제목마다 새 슬라이드 |
| 편집 오류가 `execution_error` 한 줄 | 모델이 원인을 몰라 우회 | 엔진 거부 사유 전달 |

교정 후 모델은 실패 사유(`file_not_found`, `no_change_applied`)를 보고 스스로 복구해 올바른 수정본을 만들었습니다(R31-05 트레이스).

## 3. 회귀

| 환경 | AGCore | AGTools | Gateway |
|---|---|---|---|
| Pi (Linux aarch64, QA 계정, bwrap) | **1042 passed, 0 failed** (169 skipped) | **168 passed** | **95 passed** |
| Mac (arm64) | 1019 passed, 23 failed (macOS 전용) | 168 passed | 91 passed, 2 failed (macOS UDS) |
| HD2AI | — | — | 190/190, tsc 통과 |

Pi 실패는 R3 종료 시 12건 → 0건입니다(WO-07).

## 4. 실모델 통합 검증 (Pi, QA Route = Beta와 같은 VL 모델)

증거: `evidence/r31-qualification.json` (SHA-256 `c7e46d24…ae2f`).

| 시나리오 | 결과 | 확인 방법 |
|---|---|---|
| R31-01 색인·capability | PASS | API: PDF·XLSX text_index ready, PNG 실패 아님·vision supported, FAILED 0 |
| R31-02 keyword/vector/hybrid | PASS | 검색 API 9회: 한국어 PDF 4쪽, 영어 Markdown, XLSX 시트 `분기매출` Locator |
| R31-03 검색→정독 | PASS | 트레이스 search_text → 수치·쪽 번호 정확 |
| R31-04 DOCX 저장 | PASS | 탐색기 목록에 존재, 저장 바이트를 python-docx로 독립 재열기, 거짓 저장 주장 없음 |
| R31-05 XLSX 수정 | PASS | 새 파일, C5=200, 다른 셀·수식·시트명 보존, 원본 바이트 동일 |
| R31-06 PPTX 생성·수정·재읽기 | PASS | 독립 재열기: 첫 슬라이드 보존, 제목 변경 |
| R31-07 이미지 Vision | PASS | view_page 완료, 최고 막대 Q3 |
| R31-08 본문 변경 후 재읽기 | PASS | 0.31→0.42로 바꾼 PDF를 다시 읽어 새 값 보고 |
| WO-UAT-01 재실행 | §4.1 | |

교정 전 1회차(4/8 PASS) → 최종(8/8 PASS)까지 5회 실행했습니다.

### 4.1 WO-UAT-01 실모델 UAT (R3.1 코드)

증거: `evidence/uat01-on-r31.json`. 4 PASS, 2 CHECK(둘 다 결함 아님).

| 시나리오 | 결과 | 비고 |
|---|---|---|
| UAT-02 "ㅇㅇ" 이어 읽기 | PASS | 다음 쪽을 실제로 읽음 |
| UAT-04 검색→정독 | PASS | |
| UAT-05 PDF 그림 Vision | PASS | |
| UAT-07 대화 중 파일 변경 | PASS | 바뀐 파일을 다시 읽음 |
| UAT-09 재시작 후 계속 | 동작 정상 | 이번 R3.1 첫 재실행에서 **"계속"에 남은 쪽을 지어낸 결함 재현** → 교정(문서를 끝까지 읽은 뒤의 이어 읽기도 강제로 다시 읽기). 교정 후 재시작 → "계속"에 파일을 다시 읽고 "처음부터 끝까지 모두 읽었다"고 정확히 답함. CHECK는 픽스처가 첫 턴에 전부 읽히는 판정 한계 |
| UAT-01/03 3쪽 분석 | 조건부 | 답(수치·인쇄 쪽 번호)은 정확, Vision 경로 선택(도구 선택 편차, Backlog) |

중간 1회는 QA 테스트벤치 단일 슬롯 점유(429 `qa_gateway_slot_busy`)로 대부분의 턴이 실패했습니다. 오류는 내부 URL 없이 한국어 안내로 표시됐고(R3 FIX-04), 슬롯 해제 후 재실행했습니다.

## 5. Release Gate

| 항목 | 상태 |
|---|---|
| 필수 기능 결함 종결 | 충족 (§1, §2) |
| 전체 회귀 결과 | 충족 (§3) |
| 실제 Pi 실행 검증 | 충족 (§3, §4) |
| Office 결과물 무결성 | 충족 (보존성 테스트 + R31-04~06 독립 재열기) |
| RAG·Citation 정확성 | 충족 (R31-02/03) |
| Artifact 저장 정확성 | 충족 (재읽기 해시 검증, R31-04) |
| 인증·데이터 격리 | 충족 (owner/tenant 범위 임시 문서, AGTools fail-closed 토큰, 기존 격리 회귀) |
| 플랫폼별 Capability 명확화 | 충족 (`PLATFORM_MATRIX.md`) |
| 기존 HD2AI Beta 기능 보존 | 충족 (HD2AI 190/190, WO-UAT-01 재실행) |
| 최종 호환 SHA | `RELEASE_MANIFEST.json` |

## 6. 미검증·외부 의존

- OCR(tesseract 미설치), Windows, Linux x86_64: `KNOWN_LIMITATIONS.md`, `PLATFORM_MATRIX.md`.
- 운영 Workflow 플래그 활성화: 승인·재개·복구는 회귀(1042)로 검증했지만 실모델 다단계 Workflow는 이번 실행에 포함하지 않았습니다. 운영 플래그 활성화 전 별도 실행이 필요합니다.
- 운영 Beta Route 실검증: QA Route로 수행. R3.1 운영 배포 시 같은 러너로 재확인합니다.
