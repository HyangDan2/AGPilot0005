# Workflow 상태 및 복구 이관 사전 검토

기준 코드 `5ac7df4`, 복구 HEAD `8004805`. 컴파일된 LangGraph 1개, 상위 실행 소유권 4개.
RT-01과 RT-02의 상태·복구 접점을 이번 변경 대상으로 고정한다.

```mermaid
flowchart LR
  subgraph Current["현재 · 5ac7df4"]
    C1["RT-01 · R1 DAG wave"] --> C2["RT-02 · 완료/건너뛴 단계 조회"]
    C3["Recovery API · 사람 확인"] --> C4["RT-02 · Ledger 변경 및 체크포인트 전이"]
    C4 --> C5["RT-01 · Resume"]
  end
  subgraph Proposed["이관 목표 · PENDING"]
    P1["RT-01 · DAG frontier state"] -. "완료 및 skip 관찰" .-> P2["RT-02 · 체크포인트·단계 결과 저장"]
    P3["Recovery API · Scope 및 실행 잠금"] -.-> P4["RT-01 · 명시적 복구 결정 전이"]
    P4 -. "해당 attempt만 안전하게 재무장" .-> P2
    P4 -. "abandon 시 종결" .-> P5["Resume 차단"]
  end
```

검증 기준은 결과를 모르는 쓰기의 자동 재실행 0건, 재시작 후 체크포인트와 Ledger 일치,
완료 쓰기의 재사용, 중복 복구 요청의 단일 소유권, 취소·중단 이후 재실행 금지다.
체크포인트와 Ledger의 기존 저장 형식, 클라이언트의 REST/SSE 계약을 재사용한다.
외부 실행이 끝났는지 판별할 수 없는 경우 사람의 확인과 기존 Recovery API를 사용한다.
Planner 동결 및 Desktop RC BLOCKED / Release HOLD를 유지한다.
