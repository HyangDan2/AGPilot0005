# AGPilot0005 작업 규칙 및 하네스 지침

## 1. 프로젝트 개요
- **프로젝트명**: HD2Lab Agent Core Platform (AGCore / AGPilot0005)
- **목적**: 범용 Agentic AI Runtime 개발 (FastAPI + LangGraph)
- **참조 저장소**: `Server-HQ` (`https://github.com/HyangDan2/Server-HQ`)
- **브랜딩/디자인 기준**: `AGPilot0002` (컬러 팔레트, 로고, 패비콘, 폰트 규격 준수)

## 2. 작업 원칙 및 경계
1. **단일 책임과 결합도**:
   - Single Responsibility, Loose Coupling, High Cohesion 원칙을 철저히 준수한다.
   - AGCore는 독립 백엔드 서비스이며 기존 HD2AI나 AI Gateway 내부로 병합하지 않는다.
   - Tool Gateway를 별도 서버로 분리하지 않고 AGCore 내부 모듈(Tool Registry & Dispatcher)로 구현한다.
2. **AI Gateway 연동 원칙**:
   - 기존 AI Gateway를 모델 설정과 인증 정보의 유일한 관리 주체로 유지한다.
   - AGCore는 AI Gateway를 우회하여 외부 모델 API(NVIDIA API 등)에 직접 연결하지 않는다.
   - Gateway 내부 Tool Calling 호환 계약을 점진적/비파괴적으로 설계한다.
3. **보안 및 환경 격리**:
   - 운영 서버를 개발/테스트 환경으로 직접 사용하지 않는다.
     - 예외(WO-INT-03 승인): 운영 서비스·포트·데이터·설정을 건드리지 않는 격리 회귀 실행은 Pi에서 허용한다.
       **반드시 운영 쓰기 권한이 없는 QA 계정(`hd2ai-beta-qa`)으로만 실행한다.** `pi` 계정은 운영 AGCore 실행 계정이자
       `www-data` 그룹이므로 테스트에 사용하지 않는다(2026-11-30 운영 상태 오염 사고).
       전용 폴더(`/var/tmp/wo-int03-uat01/`, 소유자 `hd2ai-beta-qa`)와 전용 venv만 사용한다.
       `tests/conftest.py`의 격리 가드가 운영 상태 폴더 쓰기 가능 시 실행을 거부하고 모든 `AGCORE_*` 경로를 임시 폴더로 고정한다.
       리눅스 전용 샌드박스(bwrap/unshare) 검증이 필요한 전체 회귀는 이 경로로 수행한다.
   - 기존 인증, Gateway, 사용자 데이터베이스를 임의로 초기화하거나 삭제하지 않는다.
   - API Key, 비밀 토큰, 사용자 세션 정보 및 개인정보를 Git, 일반 로그, 프론트엔드 Trace에 노출하지 않는다.
   - GitHub 푸시와 실제 서버 운영 배포를 엄격히 분리한다. 운영 배포는 사용자 명시적 승인 후 수행한다.
4. **브랜딩 및 UI 일관성**:
   - AGPilot0002의 다크 테마 기준 컬러(`--bg: #101110`, `--accent: #ff824f`, `--card-bg: #1b1d19`, `--olive-text: #b9c3a7`), 에셋(로고, 패비콘)을 유지/참고한다.
5. **실행 관리 및 오류 통제**:
   - Context Budget 관리(12,000 토큰 등) 및 호출 상한(max_tool_calls: 6, max_steps: 10) 준수.
   - 내부 Chain-of-Thought는 노출하지 않고 명확한 Tool Execution Trace 및 SSE 스트리밍 제공.
   - 사용자 취소 시 안전한 자원 해제.

## Autonomous Execution & Explicit Approval (PO 정책, 2026-12-15)

**명시적 승인(Explicit Approval)과 사용자의 직접 저장·실행(Manual Execution)은 서로 다른 책임이다. 승인 필요성을 이유로 실제 작업을 사용자에게 전가하지 않는다.**

- Human은 목표·요구사항을 제시하고 필요한 권한을 승인 또는 거부한다. LLM은 작업 계획, 내용 작성, Tool 선택 및 오류 교정을 담당하고, System은 기존 Validator, ApprovalAuthority, OmniToolRuntime 및 Effect Ledger로 검증·승인·실행·결과 확인을 담당한다.
- 사용자가 파일, Memory, Skill, Workflow 등의 생성·편집·저장·활성화를 요청하면 Agent가 기존의 승인된 관리형 Tool을 통해 해당 업무를 수행한다. 승인 이전에는 실제 사용자 데이터 변경을 실행하지 않는다. 승인 이후에는 승인된 대상·인자·revision·scope에 결합된 작업을 Agent Runtime이 실행하고 결과를 read-back하여 보고한다.
- 저장 승인과 활성화 승인은 별개다. Draft는 비활성으로 저장하며, 활성화가 요청된 경우 별도 명시적 승인을 받아 기존 승인·실행 계약으로 처리한다. Learning 후보의 평가 및 사람 승격 승인 조건을 유지한다. 승인을 얻었다는 이유로 다른 작업이나 후속 변경까지 허용하지 않는다.
- 사용자에게 편집기로 초안을 복사하거나, Save 버튼을 다시 눌러 저장하거나, Manager를 찾아 별도 작업을 수행하도록 강제하지 않는다. Manager UI의 수동 조회·편집·저장·활성화는 선택적 기능이며 Autonomous 경로의 필수 단계가 아니다. 기존 Work Order의 필수 수동 저장·활성화 지시는 이 PO 정책에 맞게 교정한다.
- 기존 Sole AgentRunner, UnifiedToolRegistry, OmniToolRuntime, ApprovalAuthority 및 관리형 Authoring API를 재사용한다. 범용 파일 Tool의 `.agcore/**` 보호, 인증·권한·scope 검증, 읽기 전용 Child 제한, revision 검증, secret 차단, 중복 효과 및 UNKNOWN 효과 재실행 금지를 유지한다. 승인 UI 또는 권한 연결이 실패하면 이를 명시적으로 보고하며 우회 실행하거나 저장 성공으로 처리하지 않는다.
- 실제 제품 Acceptance는 사용자 요청 → Agent 작성·검증 → 명시적 저장 승인 → Agent 실제 저장·read-back → (요청된 경우) 별도 활성화 승인 → Agent 활성화·Registry 갱신 → 실제 재사용으로 검증한다. 초안 텍스트 출력, 사용자의 수동 저장, Fixture만의 성공은 Autonomous 실기 완료 증적이 아니다.

## Non-blocking Workspace & Indexing (PO 정책, 2026-12-15)

**색인은 Agent 업무를 보조하는 기능이지, 업무 시작을 허가하는 Gate가 아니다.**

- Workspace 연결은 인증·root/scope·실제 접근 가능성 검증 후 반환하며, 전체 재귀 스캔·파일 해시·텍스트 추출·Embedding 완료를 기다리지 않는다. 기존 Worker/Queue를 재사용하여 이를 백그라운드에서 수행한다.
- 색인 중에도 채팅, 파일 탐색, 권한과 revision이 확인된 직접 읽기 및 승인된 쓰기를 제공한다. 아직 색인되지 않은 범위는 검색 결과에서 명시하며 미확인 파일·증적을 완료로 표시하지 않는다.
- 전체 스캔 동안 Workspace mutation lock을 점유하지 않는다. 짧은 commit 구간에서 scope·파일 identity·revision을 재검증한다. Hash 미확정 항목은 verified로 표시하지 않으며, 부분 스캔을 삭제 근거로 사용하지 않는다.
- 변경분 색인, 기존 캐시, 제한된 동시성, foreground 우선순위, 작업 취소·재개·재기동 복구를 지원한다. OS 이벤트는 지원 환경에서 활용하고, UNC/미지원 환경의 polling은 bounded·격리·backoff 계약을 따른다.
- 상태바/Workspace Chip에 실제 진행 상태 및 오류를 표시하되 전역 UI/Composer를 잠그지 않는다. 진행률은 측정값만 표시한다. 로컬 정상 경로 연결 p95 1초 이내는 실측 전 성능 목표이며 보안 검증을 생략해서 달성하지 않는다.

## HDAI Architecture Review Gate

모든 HDAI Work Order는 코드 리뷰 전에 아래 항목을 같은 Work Order 기록과 그림에 연결한다.
구조 변경이 없는 경우 현재 Snapshot을 참조하고 UNCHANGED를 기록한다.
기존 Architecture, Qualification 및 Research-Hub 자료를 갱신한다.

1. **GATE-01 기준선** — 제품 코드 SHA, 문서 SHA, 의존성, 환경, 현재 UML 및 실행·상태·예산·완료 소유권을 고정한다.
2. **GATE-02 영향도** — Component ID로 변경·제거·이관, 호환 계약, 안전 영향 및 목표 지표를 표시한다.
3. **GATE-03 구현** — 승인 범위 내에서 구현한다. 새로운 상위 실행 엔진은 대안 및 영향도를 먼저 문서화하고 PO 승인 없이 추가하지 않는다.
4. **GATE-04 실제 Diff** — 현재와 제안 그림을 분리하고 지점별 상태와 증거를 기록한다.
5. **GATE-05 검증** — 동일 평가군과 기준선에서 CTQ 및 성능을 비교한다. 실측·추정·대리지표·미검증을 구분한다.
6. **GATE-06 Research-Hub** — 비식별 승인 집계 및 Architecture Snapshot, Diff, 측정과 증거 연결을 갱신한다.
7. **GATE-07 PO 리뷰** — 그림에서 실제 책임과 변경을 먼저 리뷰하고 연결된 코드와 평가를 확인한다. 누락된 증거와 불일치는 완료 판정에 포함하지 않는다.
