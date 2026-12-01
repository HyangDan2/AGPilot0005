# R3.2 운영 배포 노트 (승인 후 적용)

R3.2는 운영에 배포하지 않았습니다. 운영 적용은 기존 승인 정책(백업·롤백 보고 후 승인)을 따릅니다. 아래는 R3.2 코드가 운영(Pi)에 들어갈 때 **반드시 함께 바뀌어야 하는 설정**입니다. 2026-12-01에 운영 설정을 읽기 전용으로 확인했습니다.

## 1. Gateway (AGPilot0010)

| 항목 | 현재 운영 | R3.2 적용 시 |
|---|---|---|
| `GATEWAY_OLLAMA_URL` | **설정 없음** (코드 기본값 `http://192.168.219.110:11434`에 의존) | **명시 설정 필수**: `GATEWAY_OLLAMA_URL=http://192.168.219.110:11434` (`hd2lab-ai-gateway` drop-in 또는 EnvironmentFile). R3.2에는 기본값이 없어, 빠뜨리면 `ollama` Route와 Ollama 임베딩이 `local_engine_not_configured`(503)로 실패합니다. |
| QA Gateway (`hd2ai-beta-qa-*`) | 같은 Gateway 코드를 쓰는 경우 동일 | 동일하게 명시 |
| `hd2ai-beta` Route | `system_prompt_mode: override`, `allow_task_instructions: true` | 변경 없음 (Workflow LLM Planner가 `task_instructions`를 사용) |

배포 직후 확인: `GET /internal/<ollama route>/limits` 200, 그리고 ollama Route 대화 1회가 `local_engine_not_configured`가 아님.

## 2. AGCore (AGPilot0005)

| 항목 | 현재 운영 | R3.2 적용 시 |
|---|---|---|
| `AGCORE_GATEWAY_ROUTE` | `hd2ai-beta` (`agcore-wo-int03-rc1.env`) | 유지. 지우면 모델 호출이 `gateway_route_not_configured` |
| 도구 정책 | `/var/lib/hd2lab-agcore/tool_policy.json` 존재 (`hd2ai-beta=beta-r2`, `hd2ai-public=public-safe`) | 파일이 우선하므로 `AGCORE_TOOL_POLICY_SERVICE_BINDINGS` 불필요. 단 `beta-r2` 프로파일에 `workspace_create_document`, `workspace_update_document` 추가 (R3.1부터 미반영) |
| 서비스 헤더 | nginx가 `X-HD2Lab-Service hd2ai-beta` 설정 | 변경 없음 (운영은 헤더 필수) |
| Workflow 플래그 | 꺼짐 | 켤 경우 `AGCORE_R3_LLM_PLANNER=on`과 R3 Office 어댑터 설정(R4 가이드 §7). 켜기 전 운영 Route로 `run_workflow_live.py` 재실행 권장 |
| OCR | tesseract 없음 | 운영에서 OCR을 쓰려면 `tesseract-ocr`, `tesseract-ocr-kor` 설치 + AGTools `KNOWLEDGE_OCR_ENABLED=true`, `KNOWLEDGE_OCR_LANGUAGES=kor+eng` + AGCore `AGCORE_OCR_AVAILABLE=true`. 설치하지 않으면 현재처럼 `ocr: unavailable` |
| `tzdata` | Linux는 시스템 tz 사용 | lock에 포함, 설치만 하면 됨 (동작 변화 없음) |

## 3. R3.2에서 추가·변경된 설정

| 변수 | 엔진 | 의미 |
|---|---|---|
| `AGCORE_GATEWAY_ROUTE` | AGCore | 기본값 `hd2ai-admin` → 없음 |
| `AGCORE_DEFAULT_SERVICE` | AGCore | 신규. 비운영에서 서비스 헤더 없는 호출의 서비스 (기본 없음 = 미인증) |
| `AGCORE_TOOL_POLICY_SERVICE_BINDINGS` | AGCore | 신규. 첫 기동 정책의 `서비스=프로파일` (기본 없음) |
| `AGCORE_WORKSPACE_EMBEDDING_GATEWAY_ROUTE` | AGCore | 기본값이 `AGCORE_GATEWAY_ROUTE`를 따름 (`hd2ai-admin` 제거) |
| `GATEWAY_OLLAMA_URL` | Gateway | 기본값 HD2Lab LAN 주소 → 없음 |
| `KNOWLEDGE_OCR_LANGUAGES` | AGTools | 신규, 기본 `eng` (예: `kor+eng`) |
| `KNOWLEDGE_OCR_TESSERACT_CMD` | AGTools | 신규, 기본 PATH의 `tesseract` |
| `KNOWLEDGE_OCR_PSM` | AGTools | 신규, 기본 `4` (자동 모드 3은 한국어 스캔에서 줄 누락) |
| `KNOWLEDGE_OCR_DPI`, `KNOWLEDGE_OCR_TIMEOUT_SECONDS` | AGTools | 신규, 기본 300 / 120 |

## 4. 롤백

R3.2는 설정 추가와 코드 교체뿐이며 데이터 형식 변경이 없습니다. 기존 릴리스 경로와 drop-in으로 되돌리면 됩니다. Gateway에 추가한 `GATEWAY_OLLAMA_URL`은 R3.1 이하 코드에서도 같은 값이라 롤백 시 남겨 두어도 무방합니다.
