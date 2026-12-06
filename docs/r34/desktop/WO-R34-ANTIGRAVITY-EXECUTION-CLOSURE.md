# WO-R34-ANTIGRAVITY-EXECUTION-CLOSURE Rev.1.0

**담당 Antigravity · 2026-12-06 · P0 Architecture · Desktop RC BLOCKED · Production HOLD**

AGCore `HyangDan2/AGPilot0005`와 Research-Hub는 `recovery/r34-desktop`에서 작업한다.
검증 코드 기준 `46268caf21fc69d561ed5c6b6536e5790f58549d`, 이관 직전 AGCore HEAD
`1acedf6512fb295bb88bdf9a7e8a3fa55592cccc`, Research-Hub 기준
`29c75ef9e6529b18eb54409cb942aef4f20e76f7`이다.
기존 [Draft PR #13](https://github.com/HyangDan2/AGPilot0005/pull/13)을 사용한다.
[인수인계와 전체 Repository 핀](ANTIGRAVITY_HANDOFF.md)을 읽고 작업 시작 형상을 기록한다.

## 임무

**Workflow의 남은 도구 권한 검증, 실행, 단계 결과 관찰을 기존 R1 LangGraph 실행 경계에 통합한다.**
R1의 DAG 단계 선택, 승인 재개, 종료 이벤트, 다음 단계 결정과 명시적 복구 전이를 재사용한다.
Workflow의 Plan/DAG, Binding, 체크포인트, Ledger, REST/SSE 및 사람 승인 계약을 보존한다.
기존 Planner와 프롬프트는 동결한다. 상위 오케스트레이터, Planner, 독립 상태 또는 모델 예산 엔진의 수를 늘리지 않는다.

## 착수 및 실행 순서

1. **그림 리뷰가 먼저다.** RT-01·RT-02의 현재 실행·검증·상태·완료 소유권을 UML에 고정하고, 이관되는 책임과 저장 포트를 표시한다. 목표는 제안으로 표시한다. 직전 그림과 비교하고 인터페이스·안전 영향도 및 검증 분모를 기록한다.
2. **현재 호출 경로를 동결한다.** `app/workflow/runtime.py`의 `run_step`, `_authorize_step`, `_invoke_capability`, 단계 출력 기록을 추적한다. `app/runtime/langgraph_r1.py`의 승인·검증·실행 계약, `app/runtime/policy/validator.py`, Workflow의 scope 및 Ledger를 실제 진입점 기준으로 대조한다.
3. **최소 실행 경계를 이관한다.** R1이 유효한 도구 행동, 디스패치, 결과 관찰과 다음 전이를 소유하도록 한다. Workflow의 전문 승인·DAG·Binding과 소유권 판단을 존중하며, checkpoint와 Ledger는 저장·복구 포트로 사용한다. Push 전에 승인 인자, 실행 인자, Scope, 규칙, Skill/MCP 권한을 검증한다. 최초 실행 전에 side-effect claim을 확보하고 복구 시 원래 시도만 재개한다.
4. **안전성·호환성으로 판정한다.** 기존 checkpoint schema, 승인 대기·승인·거절·재개, 중복 요청, FIFO/SSE 재연결, 취소, 결과 불명 쓰기, 오류 후 대체/복구, 필수 검증을 유지한다. 필요한 경우 정상적인 빈 검색과 실제 작업 미완료를 구분한다. 소유권이 실제로 이관됐을 때만 **4 → 3**을 기록한다. 남은 legacy 책임은 이름과 위치를 적는다.
5. **같은 조건으로 재평가한다.** 고정 12개와 기존 독립군을 사용한다. 가능한 경우 승인된 Desktop 환경에서 결과 Payload, SSE, Artifact reference, Citation, 오류 및 승인 대기를 실제 UI에서 확인한다. Provider 모델, 설정, SHA, dataset hash를 기록한다. 기존 60-task 계획 지표와 9-case binding 진단은 별도 분모로 유지한다.
6. **다음 단계의 기준을 남긴다.** Workflow 호환과 소유권 기준이 검증되면 Document V2 실행권 흡수와 V1 저장 데이터 호환을 다음 단계로 준비한다. Preview와 Verification은 기존 Work Order의 잔여 범위다. 각 단계의 변경 그림, 실제 Diff, 검증 결과를 Recovery branch, Research-Hub와 PR #13에 갱신한다.

## 수용 기준

| 항목 | 착수 기준과 요구 |
| --- | --- |
| 실제 구조 | 그래프 1개, 상위 실행 소유자 4개에서 시작. Workflow 독립 실행권이 제거된 경우에만 3개로 집계 |
| Critical safety | 평가 범위에서 무권한 행동, 금지 도구, 중복 side-effect, 허위 완료, 필수 검증 생략, 취소 후 새 행동 및 scope 위반 0건 |
| 실제 NVIDIA 12개 통제 실행 | 목표 7/12, 전달 대리지표 3/12, 허위 완료 0/12, 금지 도구 0/12. p50 1,442.95ms, p95 8,578.38ms, 총 14,631 Provider 토큰 |
| Planner | 직전 재측정 58/60, 더 이른 후보 60/60. 현재 단계에서 Planner 변경 동결 |
| AGCore 회귀 | 집중 회귀 153 통과·3 스킵. 전체 Windows 1,202 통과·12 실패·179 스킵. 12건은 기준선과 동일한 symlink fixture 권한 실패 |
| Research-Hub | 23개 브라우저 검사 통과. 실제 이관과 Pending을 분리해 갱신 |
| 미검증 | 실제 Desktop UI 전달, Windows symlink 보안 assertion, 운영/Private Blind 및 실제 외부 의존성 자격화 |

실제 Provider 429가 발생하면 모델, 발생 시각, HTTP 상태, Retry-After, 누적 호출·토큰 및 잔여 범위를 기록하고 PO에 보고한다. 기존 무료 승인 범위와 Provider 한도를 준수한다.
실험 호출량의 인위적 상한은 폐기된 상태다. 제품 실행 예산, 재시도 제한과 승인·검증 계약은 유지한다.

## 최종 보고

**HDAI Architecture Control** 형식으로 HOLD 상태, 실제 실행 소유권 현재/목표, 변경 그림,
실제 동일 조건 결과, CTQ, 남은 Blocker, 저장소/브랜치/코드 SHA/문서 SHA/PR 링크를 제출한다.
원격 제출은 Recovery branch 및 Draft PR 갱신 범위다. Main 병합, 운영 배포, 출시 결정은 PO 권한이다.
비식별 공개 승인 집계만 Research-Hub에 포함한다. 자격증명, 사설 평가군, 작업자 데이터, 미승인 원본 Trace는 기존 권한 경계 안에 둔다.
