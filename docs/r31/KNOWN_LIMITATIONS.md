# Known Limitations (WO-R3.1)

지원하지 않는 기능, 외부 의존성, 미검증 환경을 숨기지 않고 기록합니다.

## 미지원·불가

| 항목 | 상태 | 영향과 표시 방식 |
|---|---|---|
| OCR | 운영·QA 호스트에 tesseract 없음 | 스캔 PDF·이미지 속 글자는 OCR로 복원하지 않습니다. 파일 `capabilities.ocr = unavailable`, reader는 `text_not_available`(recovery `vision`). Vision 모델이 있으면 페이지를 보고 읽을 수 있습니다. OCR 결과-원본 위치 연결은 OCR 호스트 확보 후 검증 대상 |
| Windows | 미검증 | stdio MCP 불가(샌드박스 없음 → 엔진이 거부), Gateway UDS 불가 |
| Linux x86_64 | 미검증 | 가용 호스트 없음. ARM64와 같은 코드지만 실행 증거 없음 |
| XLSX 수식 재계산 | 엔진은 수식을 **저장**만 합니다 | 새로 만들거나 고친 수식의 캐시 값은 Excel/LibreOffice에서 열 때 계산됩니다. 읽기는 `=B2/C2 -> ∅`처럼 수식과 캐시 값을 구분해 보여 줍니다 |
| PPTX 테마·마스터 편집 | 생성은 기본 템플릿 또는 지정 템플릿, 편집은 텍스트·표·슬라이드 단위 | 테마/마스터 변경 연산은 없습니다. 요청하면 `engine_invalid_request`로 거부되고 파일은 바뀌지 않습니다. 편집 시 노트·표·이미지·레이아웃은 보존(테스트 `test_r31_office_fidelity.py`) |
| DOCX 머리글·바닥글·섹션 편집 | 편집 연산은 본문 단위 | 머리글·바닥글·섹션·표·이미지·스타일은 본문 편집 후에도 보존(테스트로 확인). 이 요소를 직접 바꾸는 연산은 없습니다 |
| 이미지 색인 | Vision 설명이 있을 때만 텍스트 색인 | Vision이 없으면 `SKIPPED`(보기 전용), 실패로 표시하지 않음 |

## 모델 동작 편차 (Backlog, 런타임으로 강제하지 않음)

실모델에서 관찰된 도구 선택 편차입니다. 결과 정확성이나 데이터 무결성에 영향을 주는 경우는 런타임 가드로 막았고, 나머지는 기록만 합니다.

- 파일을 이미 알 때도 `workspace_find_files`를 다시 부르는 경우.
- 본문 분석에 Vision을 쓰는 경우(정답이지만 비용이 큼).
- 검색 도구 선택(`search_text` vs `retrieve`)이 회차마다 다름.

런타임으로 막은 것: 이어 읽기 지어내기(강제 도구 호출), 거짓 저장 주장(`unverified_save_claim`), 읽은 텍스트로 통합문서 재작성(`use_update_document`), 텍스트 쓰기로 Office 파일 생성(`binary_format_requires_document_tool`).

## 운영 관련 (Server-HQ 별도 작업)

- Public `/HD2AI/` 기동 실패: `hd2chatbot-public`이 2026-11-26부터 정지(이번 범위 밖, Admin 채널은 복원하지 않음).
- 운영 Vision 중계(`systemd-socket-proxyd`, 127.0.0.1:18210)는 로컬의 모든 프로세스가 접근할 수 있는 TCP 포트입니다. Gateway가 Route 토큰을 요구하므로 소켓 접근과 같은 수준이지만, 사용자 단위 제한은 없습니다.
- `AGCORE_GATEWAY_ROUTE` 기본값은 아직 폐기된 `hd2ai-admin`입니다(125개 테스트가 표준 Route로 사용). 운영과 Desktop은 반드시 명시합니다.

## 테스트 환경

- macOS 전용 실패 23건(MCP sandbox-exec, Homebrew python 심볼릭 링크, UDS 권한): `PLATFORM_MATRIX.md`.
- 실모델 검증은 QA Route(Beta와 같은 VL 모델)로 수행했습니다. 운영 Beta Route 적용 후 같은 러너(`tests/uat_live/run_r31_qualification.py`)로 다시 확인합니다.
