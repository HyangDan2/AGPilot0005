# WO-R34 — Antigravity Handoff

2026-12-06 · AGCore / Research-Hub · Desktop RC **BLOCKED** · R3.4 **HOLD**

이 문서는 Codex 단계에서 고정한 인수 기준이다. 실행 지시는
[WO-R34-ANTIGRAVITY-EXECUTION-CLOSURE.md](WO-R34-ANTIGRAVITY-EXECUTION-CLOSURE.md)에 있다.
기존 [Architecture Review Gate](../../../AGENTS.md)와
[이전 Architecture Closure 기록](ARCHITECTURE_REFACTORING_REPORT.md)을 함께 적용한다.

## 저장소와 검증 기준

| 저장소 | 원격 기준 브랜치 | 고정 SHA | 이관 역할 |
| --- | --- | --- | --- |
| AGCore / AGPilot0005 | `recovery/r34-desktop` | `1acedf6512fb295bb88bdf9a7e8a3fa55592cccc` | 이관 문서를 추가하기 전 검증 HEAD. [Draft PR #13](https://github.com/HyangDan2/AGPilot0005/pull/13) |
| Research-Hub | `recovery/r34-desktop` | `29c75ef9e6529b18eb54409cb942aef4f20e76f7` | 현재 UML, 소유권 및 집계 증거 |
| AGTools / AGPilot0006 | `feature/wo-r33` | `a47761cf1c13d81df1d1f4f4b09658ab3cadd55e` | 원격에서 재현 가능한 의존성 기준 |
| AI Gateway / AGPilot0010 | `recovery/r34-desktop` | `c244249731e9c1b84c745189d5552af70ab1ecf6` | Gateway contract 기준 |
| HD2AI / AGPilot0011 | `recovery/r34-desktop` | `6613ac98259c348a89be3c7396c257021e52e7d6` | 원격 Desktop UI 기준 |
| Provider Adapter / CDXPilot0007 | `recovery/r34-desktop` | `4f8d55e21655e0b6fdc2e2325549c503c7948038` | 승인된 private 저장소의 연동 기준 |

실제 AGCore 평가 코드는 `46268caf21fc69d561ed5c6b6536e5790f58549d`다.
검증 HEAD `1acedf6` 이후의 이관 커밋은 문서만 추가한다. 현재 원격 복구 HEAD와 검증 코드 SHA를 실행 기록에서 각각 관리한다.
HD2AI 복사 토스트 커밋 `e5f8c924a1ddb82e15e1440b86f4b3ead4e1ada7`는 원격 복구 브랜치보다 한 커밋 앞선 로컬 형상이다.
같은 호스트의 격리 사본에만 `handoff/local-hd2ai-toast`로 보존한다.
AGTools는 원격 `feature/wo-r33`의 고정 SHA에서 가져온다.

## 인수 절차

1. 같은 호스트에서는 준비된 격리 체크아웃을 사용한다. AGCore와 Research-Hub의 작업 브랜치는 `recovery/r34-desktop`이다. 나머지 네 저장소는 고정 SHA의 참조 체크아웃이다.
2. Antigravity에서 **New Project → Add Folder**로 격리된 AGCore와 Research-Hub 폴더를 선택한다. 참조 코드가 필요할 때 해당 격리 폴더만 추가한다. **Local** 모드를 사용한다. [Antigravity 프로젝트 안내](https://antigravity.google/docs/getting-started)
3. 검증/프롬프트 명령으로 여섯 체크아웃의 원격, HEAD, 브랜치, 작업 트리 상태를 확인한다. 성공 후 W/O 전체를 첫 메시지로 사용한다.
4. 동일 호스트 밖에서는 각 원격의 승인된 접근 권한으로 체크아웃을 복원한다. 프로젝트별 고정 SHA와 같은 경우에만 기존 실험과 직접 비교한다. HD2AI 로컬 토스트 커밋의 필요 여부는 따로 기록한다.
5. 시작 결과에 코드와 증거 SHA, 영향도 UML, 테스트 환경 및 실제 통과한 범위를 남긴다. Draft PR #13과 Research-Hub 복구 브랜치에서 검토한다.

이관 대상은 Git으로 검증한 소스, 문서, 공개 검토용 집계다. 로컬 서비스 환경, 인증 설정, 작업자 데이터, 원본 평가 로그 및 운영 상태는 각 기존 권한 경계 안에서 관리한다.
같은 호스트에서 실모델이 필요한 경우 기존 승인 NVIDIA/Gateway 경로와 별도 평가 상태를 사용한다.

## 재개 전에 읽을 증거

- [RECOVERY_MANIFEST.json](RECOVERY_MANIFEST.json) — 코드, 문서 및 환경 기준.
- [ARCHITECTURE_REFACTORING_REPORT.md](ARCHITECTURE_REFACTORING_REPORT.md) — 이미 이관한 책임과 남은 실행 경계.
- [PLANNER_BENCHMARK.md](PLANNER_BENCHMARK.md) — 고정 평가군의 결과와 한계.
- [ARCHITECTURE_QUALIFICATION.json](ARCHITECTURE_QUALIFICATION.json) — 비식별 집계, 모델 및 평가군 식별자.
- [상태·복구 사전 그림](architecture-closure/WORKFLOW_RECOVERY_PREWORK.md) 및 [Research-Hub 실제 변경 그림](https://github.com/HyangDan2/Research-Hub/blob/29c75ef9e6529b18eb54409cb942aef4f20e76f7/public/data/research/R-001-HDAI/architecture/diagrams/recovery-diff.svg).
