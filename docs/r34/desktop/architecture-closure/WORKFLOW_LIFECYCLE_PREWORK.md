# Workflow 승인·재개·완료 이관 — 변경 전 검토

기준선은 AGCore 코드 `8cacbb1` 및 문서 HEAD `fc942d9`다. Runtime 소유권은 4개이고
목표는 1개다. 이 작업은 RT-01/RT-02 경계에 한정한다.

```mermaid
flowchart LR
    subgraph Current["현재 · 8cacbb1"]
        API["Workflow API"] --> W["RT-02: Resume 이전 승인 소비 및 상태 기록"]
        W --> R["RT-01: DAG Wave"]
        R --> T["RT-02: 승인 대기 · 종료 기록 / 이벤트"]
    end
    subgraph Change["이관 목표 · PENDING"]
        AN["Workflow API · Scope · Lease"] -.-> RN["RT-01: Resume Admission"]
        RN -.-> DN["RT-01: DAG Wave · 승인 대기 전이"]
        DN -.-> FN["RT-01: 완료 판정 · 종료 전이"]
        FN -.-> DATA["RT-02: 기존 Checkpoint · Ledger · SSE 포트"]
    end
```

이관 검증 기준은 기존 체크포인트에서 재개, 승인 토큰의 대상 및 인자 결합, 종료된 쓰기의
중복 방지, 결과 Payload와 journal replay의 일치다. 승인 대기는 사라진 근거, 취소 및
자동 재시도와 별도로 기록한다. 완료한 읽기는 결과가 없을 때 명시적인 응답을 제공한다.
명시적으로 요구한 근거가 없으면 기존 partial/evidence 계약을 사용한다. Planner는 동결한다.
