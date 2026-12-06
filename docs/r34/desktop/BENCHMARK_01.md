# WO-R34-DESKTOP-BENCHMARK-01

2026-12-04 · Portable Desktop 개발 검증 · **Release HOLD**

## Preflight 및 Phase 2

5개 저장소의 체크아웃 SHA와 실측 경로 설정은 `RECOVERY_MANIFEST.json`에 기록했다. Adapter, Gateway, AGCore, AGTools, HD2AI의 HTTP Health는 모두 200이었다. NVIDIA `nvidia/nemotron-3.5-super-vl-120b-a12b`에서 SSE, 추론 토큰 및 도구 호출을 관찰했다. 모델 리비전은 제공되지 않았다. 현재 Desktop Gateway 입력 창은 32,768 토큰, 출력 상한은 4,096토큰이다. 임베딩은 Ollama `qwen3-embedding:0.6b`, 1,024차원, GTX 1070 Vulkan이다.

| 검증 | 결과 |
| --- | --- |
| Prompt preservation | Gateway와 실제 Adapter 코드에 합성 HTTP transport를 연결했다. 동기와 스트리밍 각 21쌍에서 역할, 순서, 도구 쌍, Sentinel을 포함한 메시지가 최종 송신 직전까지 동일했다. 각 모드에서 Adapter 단독과 Gateway 경유의 최종 JSON 바이트 해시도 일치했다. |
| 합성 메시지 SHA-256 | `94bc9fe43371d8abb0cd7c124b8be5aa996459c1d90a2f0837e8609e90bb8bdf` |
| 합성 최종 Body SHA-256 | 동기 `b2ca69e3ef9d71dd714ae1d996049bb9e6679d19604fa82aed1d2b99b4abfd3f`, SSE `85592724fff4412bec0526d1d6288c5661a2bff67409e988575338825fa7f860` |
| Fallback 및 Safe Retry | Gateway의 합성 429 fallback에서 두 HTTP 요청 모두 동일한 메시지를 사용했고 폐기된 1차 추론이 응답에 섞이지 않았다. Gateway 계약 18개, Adapter 계약 8개, AGCore 안전 재시도·컨텍스트·메모리 포함 32개가 통과했다. 실제 대체 Provider 전환은 미검증이다. |
| 실제 Context Overflow | Gateway HTTP 422 `context_exceeded`, 추정 65,556 대 입력 예산 32,767토큰, `provider_dispatched=false`. |
| 실제 NVIDIA 최종 Egress | 실서비스에서 입력 Sentinel의 응답을 확인했다. 현재 Adapter에 최종 송신 바이트 해시를 제공하는 진단이 없어 실제 NVIDIA 요청의 End-to-End Hash는 열린 상태다. 이 경로로 답변 품질·인용·Oracle 평가를 채점하지 않았다. |

## BP-01 LLM 및 Gateway 성능

동일한 합성 프롬프트, 60 입력 토큰, temperature 0.2, max output 512, 동시성 1, 무재시작 상태에서 Adapter 단독과 Gateway 경유를 교차 순서로 3쌍씩 실행했다. TTFT는 첫 표시 가능한 답변 토큰까지의 시간이다. 처리율은 추론 토큰을 포함한 `completion_tokens / 전체 시간`이다.

| 경로 | 추론 | TTFT 중앙값 ms | 종료 중앙값 ms | 종료 범위 ms | 출력 토큰 | 추론 토큰 | 처리율 중앙값 tok/s |
| --- | --- | ---: | ---: | ---: | --- | --- | ---: |
| Adapter | Off | 256 | 493 | 460–641 | 18 | 0 | 36.54 |
| Gateway → Adapter | Off | 271 | 480 | 377–3,275 | 18 | 0 | 37.50 |
| Adapter | Low | 1,136 | 1,228 | 1,218–1,280 | 162–179 | 143–160 | 134.66 |
| Gateway → Adapter | Low | 1,306 | 1,432 | 1,385–1,954 | 180–185 | 161–166 | 129.20 |

12/12 SSE가 완료됐으며 12/12 응답에서 Sentinel 두 개를 확인했다. Off 경유에서 첫 답변은 271ms였으나 완료까지 3,275ms 걸린 표본이 있었다. 원인은 단일 표본으로 특정할 수 없다. 실제 모델 추론 변동이 포함된 짝별 중앙 차이는 Off −83ms, Low +214ms였다. 별도로 추론 시간이 0인 합성 ASGI transport에서 Gateway 경유 추가 비용이 동기 17.28ms, SSE 20.14ms였다. 이 수치에는 Gateway의 로컬 요청 처리 및 사용량 기록 비용이 포함된다.

Gateway 계약 취소는 생성 상태에서 HTTP 200, 승인 7.01ms, 조회 상태 `cancelled`였다. NVIDIA 서버 측 작업 종료나 과금 차단은 측정하지 않았다. Provider cold start, 실제 timeout, High의 성능, AGCore 단독 증가분은 미측정이다. Adapter 설정에서 NVIDIA Medium은 Low로 매핑된다.

## BP-02 RAG

`desktop-synthetic-rag-smoke-v2`, 합성 문서 108개, 답 있는 질의 24개, 답 없는 질의 8개를 사용했다. 인덱스 구축은 32.98초였다. 후보 및 게이트는 각 질의의 예상 근거를 평가했다.

| 조건 | Recall@10 | Recall@50 | Recall@100 |
| --- | ---: | ---: | ---: |
| Lexical 단독 | 11/24 | 11/24 | 11/24 |
| Dense / Hybrid ungated | 23/24 | 24/24 | 24/24 |
| 제품 Hybrid gate 통과 후 정확 근거 | 15/24 | — | — |

답 있는 9/24가 빈 검색으로 끝났으며, 답 없는 8건 중 4건이 빈 검색으로 끝났다. 영어 질의는 12/12, 한국어 질의는 3/12가 게이트를 통과했다. 검색 p50/p95 110.80/135.36ms, 별도 임베딩 호출 p50/p95 88.96/109.54ms였다. 동일 데이터의 별도 컨텍스트 조립 실행에서 게이트 결과가 재현됐고, 4,096토큰 상한에 추가된 문서 컨텍스트 추정치는 p50 525토큰, 최대 600토큰이었다. 검색 결과 유무와 모델의 응답·거부 정확도는 별개다. 실제 인용, grounded answer, Pure LLM, Oracle gold evidence 비교는 미측정이다.

## BP-03 메모리와 압축

`r34-longhorizon-witness-v1`, seed 3404, 공통 추정 입력 예산 12,000토큰. 최신·과거 근거 문장의 정확한 포함 여부를 판정했다. H+S+M은 실제 ContextManager에 최근 이력과 조회 메모리를 함께 넣은 로컬 투영 실험이다. 메모리 실험은 최신·과거 값을 Workspace에 명시적으로 심었으므로 대화에서 메모리를 자동 추출하는 성공률은 포함하지 않는다.

| 턴 | 최근 이력 | 압축 | 요약만 | 메모리만 | 요약+메모리 | H+S+M | 압축 전 → 후 토큰 | 압축 ms |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: |
| 50 | 6/6 | 6/6 | 0/6 | 6/6 | 6/6 | 6/6 | 7,483 → 7,483 | 0.17 |
| 100 | 7/10 | 9/10 | 6/10 | 10/10 | 10/10 | 10/10 | 15,285 → 11,322 | 1.67 |
| 200 | 4/20 | 1/20 | 1/20 | 20/20 | 20/20 | 20/20 | 30,435 → 11,379 | 2.23 |
| 500 | 0/51 | 0/51 | 0/51 | 51/51 | 51/51 | 51/51 | 76,100 → 11,378 | 6.46 |

500턴 압축에서 토큰은 약 85% 감소했으며 개정 8건 중 7건은 과거 값만 남았다. 메모리 결합에서는 현재 51건과 과거 8건이 함께 노출됐다. 과거 값이 노출되므로 어떤 값을 모델이 선택하는지는 별도 검증이 필요하다. 500턴 메모리 조회 p95는 10.94ms였다. 실제 답변 정확도 및 과거 시점 질문에 대한 답변은 미측정이다.

## BP-04 및 BP-05 Agent와 Office

실제 NVIDIA를 쓰는 HD2AI API → AGCore → AGTools 경로에서 격리된 합성 대화를 실행했다. 아래는 기능 스모크로, 모델 품질 점수나 난이도별 모집단 성공률로 사용하지 않는다.

| 기능 | 검증 | 도구 호출 / 모델 호출 | 첫 답변 / 종료 ms | Provider 합계 입력 / 출력 |
| --- | --- | ---: | ---: | ---: |
| 일반 채팅 | 실행 완료 | 0 / 1 | 573 / 637 | 6,927 / 3 |
| L1 계산 | `math.calculate` 완료, 결과 703 포함 | 1 / 2 | 4,757 / 4,864 | 14,003 / 44 |
| L2 DOCX → 추출 → 계산 | `get_outline`, `read_section`, `math.calculate` 완료, 시험 코드·기간·703 포함 | 3 / 4 | 2,741 / 3,230 | 7,327 / 181 |

관측된 도구 이벤트 4개에서 실패가 없었다. 인자 확인용 별도 반복에서 계산기 2/2가 정확한 식으로 호출됐다. 나머지 도구의 인자율, Invalid 요청률, 복구율, 부작용 감사, L3 성공률은 미검증이다. 제품 Office 경로의 기존 격리 검증에서 DOCX/PPTX의 안전 저장은 `artifact_verification_required` / `vision_grant_unavailable`로 차단됐다. 이번 preflight도 `image=false`였고 기본 LibreOffice 경로/PATH에서 렌더러를 찾지 못했다. AGTools DOCX/PPTX·렌더·Vision 계약 테스트 24개는 통과했다. 실제 이미지 렌더·Vision·보정·Canvas 지연과 검증 후 커밋은 열린 상태다.

## BP-06 규모 및 자원

Windows Desktop, Intel i7-7700, NVIDIA GTX 1070 8 GiB, 드라이버 560.94. 검색 규모 실험은 합성 균등 코퍼스와 `local-hash-v1`을 사용한다. BP-02의 실제 Vulkan 임베딩 실험과 별도 표본이다. 메모리 규모는 각 40회로 워밍 후 전면 파싱이 발생하지 않았다.

| 메모리 엔트리 | Cold build ms | Warm p50 / p95 / 최대 ms | 캐시 조회 p95 ms |
| ---: | ---: | ---: | ---: |
| 100 | 408.3 | 9.19 / 33.22 / 81.3 | 14.97 |
| 1,000 | 507.6 | 14.49 / 20.33 / 21.2 | 11.74 |
| 10,000 | 1,702.4 | 61.02 / 72.62 / 129.6 | 10.59 |

| 청크 실제 수 | 구축 방법 / 초 | Hybrid cold ms | Hybrid p50 / p95 ms | Warm n | 프로세스 Peak RSS MB |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1,080 | 실제 Indexer / 41.1 | 26.3 | 31.19 / 42.56 | 32 | 302.1 |
| 10,081 | 실제 Indexer / 567.8 | 63.2 | 63.38 / 87.54 | 32 | 302.1 |
| 100,000 | 저장소 일괄 적재 / 97.3 | 159.6 | 165.12 / 225.95 | 8 | 916.2 |

100K의 Vector cold는 2,714.9ms였다. Hybrid cold는 같은 프로세스에서 Vector 실행 후 시작했으므로 벡터 캐시 초기화 비용을 포함하지 않는다. 100K p95는 표본 8개의 탐색 지표다. 별도 12개 호스트 스냅샷에서 GPU 이용률 11–41%, VRAM 2,945–2,965 MiB가 관측됐다. 이는 Desktop 전체 값이며 Local Hash 검색 자체의 GPU 사용량으로 귀속할 수 없다. 동일 구간에서 scale 프로세스는 약 13초 동안 CPU 시간 12.76초를 사용했다. 결과는 `r34-bp06-host-samples.json`에 남겼다.

Ollama Vulkan 임베딩을 각 동시성에서 4배치 실행했고 28/28 호출 모두 1,024차원으로 성공했다. 1/2/4 동시 요청에서 평균 배치 종료 29.10/46.90/81.12ms, 최대 31.81/48.74/85.44ms였다. 해당 동시성 결과는 로컬 임베딩에만 해당한다.

## BP-07 Ablation 및 개선 우선순위

| 요청 모드 | 현재 증거 |
| --- | --- |
| M0 Direct Provider | 순수 업스트림 미실행. 동일 자격 증명의 활성 설정은 Adapter 프로세스에만 있다. Adapter 단독은 중간 계층을 포함한다. |
| M1 Gateway Only | 실제 Gateway → Adapter → NVIDIA와 Adapter 단독 비교. 인과적 Provider 분리는 합성 transport에서만 수행했다. |
| M2 Core Intelligence off | 일반 채팅 경로를 기능 스모크로 측정했다. 공통 지침·정책·컨텍스트 조립을 모두 끄는 기존 스위치는 확인되지 않았다. 입력 토큰 차이는 요청 구성이 달라 순수 Runtime 증가분으로 계산하지 않았다. |
| M3 RAG | 검색 게이트 및 후보를 같은 질의로 비교했다. 생성·인용 gain은 열린 상태다. |
| M4 Memory / M5 Compacting | 같은 12K 토큰 예산에서 입력 투영을 비교했다. 실제 모델 답변 gain은 열린 상태다. |
| M6 Tool Execution | 계산 및 DOCX→계산 도구 성공. 도구 비활성화와 동일 업무의 짝비교는 열린 상태다. |
| M7 Full | 여러 계층이 연결된 기능 스모크 완료. Vision 및 품질 평가 계약이 열린 상태라 전체 gain은 미산출이다. |

1. QA Adapter에 합성 요청으로 좁힌 최종 Egress 해시 관측을 확보하고 승인된 두 번째 경로에서 fallback을 재현한다. 이후 같은 프롬프트와 모델·추론·예산으로 M0와 가능한 M1–M7 경로 및 Oracle을 실행한다.
2. 한국어 9건의 검색 게이트 탈락과 무근거 검색 통과 4건을 분리해서 분석한다. 후보를 더 늘리기 전에 언어별 게이트 신호를 확인한다.
3. 압축에서 최신과 과거 값을 구분한 뒤 200·500턴에서 현재 근거와 주요 결정 보존을 재검증한다. 격리된 Workspace의 메모리 최신값 자동 추출과 실제 모델의 과거값 혼동도 각각 측정한다.
4. 실제 Vision grant 및 Windows 렌더러를 준비한 뒤 후보 보정, Safe Commit, Revision Preservation 및 Canvas 지연을 실행한다.

## 재현 및 원시 데이터

AGCore 체크아웃에서 기존 Portable Desktop을 실행 중인 상태로 호출한다. 합성 transport와 로컬 scale은 외부 모델 연결이 필요 없다. 신규 벤치마크 JSON은 상위 `evidence` 폴더에 있으며 인증 토큰과 답변·추론 원문을 제외했다. `portable-qualification.json`은 기존 개발 검증 자료다. 현 실행의 scale JSON에는 Latency 분포를 요약한 값이 있으며 재사용 Runner는 검색 원시 지연과 최대값도 내보낸다.

```powershell
..\.venv\Scripts\python.exe tests/uat_live/run_r34_transport_benchmark.py --workspace .. --out ../evidence/r34-phase2-transport.json
..\.venv\Scripts\python.exe tests/uat_live/run_r34_desktop_benchmark.py --desktop-state ../.state/desktop --repeats 3 --sections performance --out ../evidence/r34-bp01-performance.json
..\.venv\Scripts\python.exe tests/uat_live/run_r34_desktop_benchmark.py --desktop-state ../.state/desktop --sections controls --out ../evidence/r34-bp01-controls.json
..\.venv\Scripts\python.exe tests/uat_live/run_r34_desktop_benchmark.py --desktop-state ../.state/desktop --sections agent --out ../evidence/r34-bp04-agent-traces.json
..\.venv\Scripts\python.exe tests/bench/r34_desktop_semantic_smoke.py --desktop-state ../.state/desktop --state ../.state/semantic-smoke-v2-context --gated --out ../evidence/r34-bp02-retrieval-context.json
..\.venv\Scripts\python.exe tests/bench/r34_baseline_local.py --only longhorizon --out ../evidence/r34-bp03-witness.json
..\.venv\Scripts\python.exe tests/bench/r34_baseline_local.py --only context,memory,rag --corpus uniform --out ../evidence/r34-bp06-scale.json
..\.venv\Scripts\python.exe tests/uat_live/run_r34_desktop_benchmark.py --desktop-state ../.state/desktop --sections embedding --out ../evidence/r34-bp06-embedding-concurrency.json
```
