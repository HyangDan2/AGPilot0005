# R4 Downstream Integration Guide (WO-R3.2 공통 Upstream 기준 형상)

R4(Desktop BYOK, AgentWorks, Coding Agent)는 이 문서의 계약만으로 엔진을 조립합니다. R3.2부터 엔진에는 특정 HD2Lab 운영 환경의 Route·서비스·LAN 주소가 기본값으로 들어 있지 않습니다. 배포가 아래 값을 명시합니다. R3.1 가이드(`docs/r31/R4_INTEGRATION_GUIDE.md`)의 내용 중 바뀐 부분만이 아니라 전체를 이 문서로 대체합니다.

## 1. 구성 요소와 연결

```
UI ──HTTP──▶ AGCore (:8200) ──HTTP──▶ AGTools (:8006)   문서 파싱·지식·Office·OCR·Vision 중계
                 │                        │
                 └──HTTP 또는 UDS──▶ AI Gateway ◀──HTTP──┘   Provider(BYOK custom engine / NVIDIA / Ollama)
```

세 엔진은 각각 독립 프로세스(`uvicorn`)이며 loopback TCP만으로 Linux x86_64/ARM64, macOS, Windows에서 기동·연결됩니다(`PLATFORM_MATRIX.md`). 기준 SHA는 `RELEASE_MANIFEST.json`.

## 2. 반드시 지정할 설정

| 변수 | 엔진 | 기본값 (R3.2) | 지정하지 않으면 |
|---|---|---|---|
| `AGCORE_GATEWAY_ROUTE` | AGCore | 없음 | 모델 호출이 `gateway_route_not_configured`로 실패 |
| `AGCORE_GATEWAY_URL` (HTTP) 또는 `AGCORE_GATEWAY_SOCKET` (UDS) | AGCore | URL `http://127.0.0.1:8080`, 소켓 서버 경로 | 소켓 파일이 없으면 URL 사용 |
| `AGCORE_GATEWAY_TOKEN` | AGCore | 없음 | Gateway가 401 |
| `AGCORE_TOOL_POLICY_SERVICE_BINDINGS` | AGCore | 없음 (`서비스=프로파일,…`) | 첫 기동 정책에 서비스가 없어 모든 도구 거부 (기존 정책 파일이 있으면 그 파일이 우선) |
| `AGCORE_DEFAULT_SERVICE` | AGCore | 없음 | 비운영 환경에서 `X-HD2Lab-Service` 없는 호출은 미인증 (운영은 원래 헤더 필수) |
| `AGCORE_STATE_DIR` | AGCore | `/var/lib/hd2lab-agcore` | 서버 경로에 상태 저장 — Desktop은 사용자 데이터 폴더로 |
| `AGCORE_TRUSTED_PROXY_SECRET` (+ `AGCORE_TRUSTED_PROXY_IPS`) | AGCore | 없음 | 신뢰 프록시 헤더 무시 |
| `DOCUMENT_SERVICE_TOKEN` (AGTools) = `AGCORE_AGTOOLS_TOKEN` = `AGCORE_WORKSPACE_AGTOOLS_TOKEN` (AGCore) | 둘 다 | 없음 | AGTools가 모든 인증 거부 (fail-closed) |
| `HD2_DATA_DIR` | AGTools | 저장소 `data/` | 사용자 데이터 폴더로 지정 |
| `KNOWLEDGE_VISION_GATEWAY_URL/ROUTE/TOKEN` | AGTools | 없음 | Vision 미구성으로 정직 보고 |
| `GATEWAY_POLICY`, `GATEWAY_CALLERS`, `GATEWAY_DYNAMIC_KEYS` | Gateway | 없음 | 기동 불가 / 키 저장소 기본 위치 |
| `GATEWAY_OLLAMA_URL` | Gateway | **없음 (R3.2에서 HD2Lab LAN 기본값 제거)** | `ollama` Route가 `local_engine_not_configured` |

전체 설정 표면은 `docs/r31/CONFIG_SURFACE.md`, R3.2에서 추가·변경된 설정은 `DEPLOYMENT_NOTES.md` §3.

## 3. BYOK 모델 연결 (Desktop)

사용자 Provider 키는 Gateway의 custom engine으로 연결합니다.

1. Gateway 정책의 `custom_engines`에 `{"id", "name", "base_url", "model", "key_ref"}`를 둡니다. `base_url`은 OpenAI 호환 `/v1` 주소(https, 또는 사설·loopback IPv4의 http).
2. 키는 `GATEWAY_DYNAMIC_KEYS` 파일(쓰기 전용 저장소)에 `{key_ref: key}`로 둡니다. 키는 응답·로그·정책 파일에 나타나지 않습니다.
3. Route는 `engine: "custom"`, `model: <engine id>`. 임베딩·Vision은 `model_capabilities`로 선언합니다.
4. 로컬 Ollama(Desktop)는 `GATEWAY_OLLAMA_URL`이 아니라 custom engine(`http://127.0.0.1:11434/v1`)으로 등록합니다. `GATEWAY_OLLAMA_URL`의 local engine은 사설 LAN·`.local` 주소만 허용합니다.

같은 구성이 `tests/portable/run_portable_qualification.py`의 `Stack.gateway_env()`에 그대로 있습니다(정책은 Gateway 자신의 마이그레이션 코드로 생성).

## 4. Gateway 전송

- AGCore → Gateway: HTTP(`AGCORE_GATEWAY_URL`) 또는 UDS(`AGCORE_GATEWAY_SOCKET`). Windows는 HTTP만.
- AGTools → Gateway (Vision): HTTP URL만. UDS 전용 Gateway 앞에는 로컬 중계(운영: `systemd-socket-proxyd`)를 둡니다. Desktop은 Gateway를 127.0.0.1 TCP로 기동하면 중계가 필요 없습니다.
- macOS에서 UDS 경로는 104바이트 이하여야 합니다.

## 5. 파일 Capability와 OCR

워크스페이스 파일의 `capabilities` 계약은 R3.1과 같습니다(`direct_read`, `text_index`, `vector_index`, `vision`, `ocr`). R3.2에서 OCR이 실제로 동작합니다.

- AGTools: `KNOWLEDGE_OCR_ENABLED=true`, `KNOWLEDGE_OCR_LANGUAGES=kor+eng`, 필요하면 `KNOWLEDGE_OCR_TESSERACT_CMD`(Windows는 `tesseract.exe` 경로). 설정한 언어 데이터가 하나라도 없으면 OCR은 `ocr_language_missing`으로 사용 불가를 보고합니다.
- AGCore: OCR 엔진을 갖춘 배포는 `AGCORE_OCR_AVAILABLE=true`로 파일 capability `ocr=available`을 알립니다.
- 스캔 PDF는 업로드 파이프라인(색인)과 리더(정독) 양쪽에서 텍스트 층이 없는 쪽만 OCR하며, 쪽 번호·인쇄 쪽 표시·Citation이 원본 쪽을 가리킵니다.

## 6. Office Artifact

R3.1 계약 그대로입니다(`workspace_create_document`, `workspace_update_document`, 저장 후 재읽기 해시가 같을 때만 `saved: true`). 운영 도구 정책 프로파일에 이 두 도구가 있어야 합니다.

## 7. Workflow (R3 런타임)

- LLM Planner(`AGCORE_R3_LLM_PLANNER=on`)는 계획 계약을 Gateway `task_instructions`로 보냅니다. Route는 `allow_task_instructions: true`여야 합니다. 허용하지 않는 Route에서는 system 메시지로 자동 대체되며, `system_prompt_mode: override` Route에서는 이 경우 계획이 결정적 Planner로 대체(`planner_source: deterministic_fallback`)됩니다.
- Office 실행에는 `AGCORE_R3_OFFICE_ADAPTER=runtime`, `AGCORE_R3_OFFICE_AGCORE_URL/AGTOOLS_URL/…_TOKEN`, 기계 자격 증명 범위(`AGCORE_CREDENTIAL_SCOPES/SECRETS`), `AGCORE_R3_CHECKPOINT_DB`, `AGCORE_R3_LEDGER_DB`가 필요합니다(`tests/uat_live/run_workflow_live.py`의 `WorkflowStack`).
- 승인 대기는 재시작 후에도 유지되고, 결과가 불확실한 부수효과(시간 초과)는 자동 재시도 없이 `recovery_required`로 멈춥니다. `retry`/`abandon`은 사람 사용자만 결정합니다.

## 8. 플랫폼

`PLATFORM_MATRIX.md`. Windows에서는 stdio MCP를 쓸 수 없습니다(개발용 opt-in 포함 fail-closed). HTTP MCP만 가능합니다.

## 9. 배포 산출물

`RELEASE_MANIFEST.json`의 tar.gz와 SHA-256. 의존성은 각 저장소 `requirements.lock`(R3.2에서 `tzdata` 추가)으로 고정합니다. 산출물에 데이터베이스·trajectory·자격 증명 파일은 없습니다.
