# Desktop Provider Adapter 분리·통합 사전 검토 (GATE-01 / GATE-02)

- **Work Order**: `HDAI PO — Desktop Provider Adapter Integration Handoff` (`CDXPilot0007` `fix/desktop-runtime-separation` · `223903491bf9ef1df45f4cec0ed89ba8f2c37e69`)
- **기준 저장소**:
  - `AGPilot0005` (`recovery/r34-desktop`, 코드 `cba1fd4`, 문서 `2f74be5` · Sole LangGraph 1 owner)
  - `AGPilot0010` (`recovery/r34-desktop`, `c244249`)
  - `CDXPilot0007` (`fix/desktop-runtime-separation`, `2239034`)
  - `AGPilot0006` (`feature/wo-r33`, `a47761c`)
  - `Research-Hub` (`recovery/r34-desktop`, `62b8b1e`)
- **출시 상태**: Desktop RC **BLOCKED** · Production **HOLD**

## 1. 목표 토폴로지 UML (Server 보존 · Desktop 무-Gateway 직결 · 공통 Engine 1종)

```mermaid
flowchart LR
  subgraph Server["Server Edition (보존)"]
    S_AG["AGCore (RT-01)"] --> S_GW["AGPilot0010 Server Gateway\n(Admin UI · auth.sock · Policy/Personas)"]
    S_GW --> ENG["hd2-inference-engine==0.1.0\n(중립 공통 추론 패키지)"]
  end
  subgraph Desktop["Desktop Edition (No Server Gateway)"]
    D_L["Desktop Launcher\n(Port · PROVIDER_ADAPTER_TOKEN · Lifecycle)"] -. manages .-> D_AD["CDXPilot0007 Provider Adapter\n(Loopback · Memory BYOK · desktop_policy)"]
    D_AG["Local AGCore (RT-01)\nroute=provider-adapter"] --> D_AD
    D_AG --> D_TL["AGTools (AGPilot0006)"]
    D_AD --> ENG
  end
  ENG --> PROV["Providers (NVIDIA / Ollama / OpenAI-compatible)"]
```

## 2. 변경 및 보존 계약 대조

| 영역 | 변경 전 | 변경 후 (이 Work Order) |
| --- | --- | --- |
| 공통 Inference Engine | `AGPilot0010/engine.py` + `CDXPilot0007/provider_adapter/_bundled/engine.py` 임시 복제 | `AGPilot0010/packages/hd2_inference_engine` (`hd2-inference-engine==0.1.0`) 단일 패키지 추출 → Server Gateway와 Desktop Adapter가 동일 버전 소비, `_bundled/` 제거 |
| Desktop 모델 호출 경로 | `Local AGCore → Server Gateway(:7752, portable) → CDXPilot0007(:8767)` | `Local AGCore → CDXPilot0007(loopback, route=provider-adapter)` 직결 (Server Gateway 프로세스 제거) |
| AGCore Client (`app/gateway/client.py`) | `/internal/{route}/chat/completions`, `/limits`, `/status` (Gateway 전용 `/status` 가정) | Desktop `provider-adapter` 바인딩 지원(`/health` + `/internal/provider-adapter/limits` 분리 조회, `/embeddings` identity 및 `/rerank` 소비 지원) |
| Desktop Launcher | Gateway 포함 3-프로세스(`run_portable_qualification.py`) | `app/desktop/launcher.py` + `tests/portable/run_desktop_integration.py` (Gateway 없음, `provider_adapter.cli` + `PROVIDER_ADAPTER_TOKEN` + 포트 관리, `PROVIDER_ADAPTER_GATEWAY_ROOT` 미설정) |
| Server Edition | `AGCore → Server Gateway → Providers` | 100% 보존 (`AGPilot0010` 회귀 109 passed 유지) |

## 3. 금지 사항 및 수용 게이트

- **금지**: Desktop에 Server Admin UI 포함, `auth.sock` 의존, 별도 Gateway 프로세스 강제, Agent Runtime 중복 구현, Inference Engine 이중 유지보수.
- **Gate A (독립 Wheel QA)**: 소스 체크아웃 외부의 새 격리 Python >=3.12 venv에 `hd2-inference-engine` + `hd2-provider-adapter` wheel 설치 → start/health/configure/fixture chat/streaming/embedding/rerank/cancel/stop/restart 검증, 서버 import/포트 0건, Adapter 전체 회귀.
- **Gate B (Desktop Integration · No Gateway)**: `Local AGCore + AGTools + CDXPilot0007` 기동 → 직접 호출, context limit, tool continuation, embedding identity 및 실제 RAG 경로 검증.
- **Gate C (독립 회귀)**: Server Gateway 회귀(`AGPilot0010`), Adapter 회귀(`CDXPilot0007`), AGCore 회귀(`AGPilot0005`), Research-Hub 갱신 및 23개 브라우저 QA.
