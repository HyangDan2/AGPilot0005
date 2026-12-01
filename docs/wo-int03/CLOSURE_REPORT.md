# WO-INT-03 + WO-UAT-01 종결 보고 (RC: wo-int03-uat01-rc1, AGCore ce79c08, 2026-12-01)

범위: WO-INT-03(FIX-01~06), WO-UAT-01(WP-01~07), HD2AI Admin→Beta 통합, Gateway Admin Route 정리,
Beta 대화 화면(시간순)·파일 탐색기 CRUD, Office 포함 툴 보완, AGCore Execution Console UAT 결함 3건.
main 병합과 운영 배포는 하지 않았다. 배포는 `DEPLOYMENT_AND_ROLLBACK.md`대로 최종 승인 후 진행한다.

## 1. 결과 요약

| 항목 | 상태 | 근거 |
|---|---|---|
| FIX-01 세션 첨부 색인 (QP-15) | **종결** | AGTools dk/v1 검색이 호출자 소유 기존 문서를 원본 복사 없이 함께 검색한다. 첨부 검색은 대화 tenant로만 제한. QP-15 strict xfail은 Pi 실스택에서 PASS |
| FIX-02 분석 스냅샷 (KI-05) | **종결** | REST, SSE, 재시작 후 응답에 근거 범위·누락·사유·출처를 담는다. 재시작 동일성 테스트 |
| FIX-03 XLSX·이미지 첨부 | **종결** | 매직 바이트 검증(매크로 거부), 시트별 청크, 이미지는 Vision만 텍스트 출처이고 Vision이 없으면 지어내지 않는다. 브라우저 E2E로 PDF·XLSX 첨부 확인 |
| FIX-04 오류 처리 (KI-01, QP-18) | **종결** | `network_error`를 한국어로 정규화하고, 입력 복원과 동기 잠금을 적용했다. Mock 폴백 기본값은 off. 런 오류에서 원문과 내부 URL을 제거했다(E2E에서 발견해 수정) |
| FIX-05 브라우저 E2E | **실행·통과 11/11** | Chromium, 실제 AGCore/AGTools/Gateway 프로세스, desktop/390/320 (`AGPilot0011/e2e`) |
| FIX-06 릴리스 엔지니어링 | **준비 완료** | 산출물 SHA-256, Full SHA, 기능 플래그 고정, 롤백 절차(현행 운영 기준) |
| WP-02 통합 Reader | **종결** | 모드(auto/raw_text/indexed_chunks/direct_parse), 색인과 독립된 원본 직접 파싱, page_range, 서버 커서, 물리 페이지와 인쇄 페이지 구분 |
| WP-03 검색→읽기 | **종결** | 검색 결과에 위치 정보, `read_cursor`, `neighbor_chunks`를 붙이고 file_id/file_ids를 하나의 계약으로 맞췄다. 결과가 없으면 `no_search_results` |
| WP-04 멀티턴 | **종결 (실모델 결함 2건 교정)** | 서버 측 대화 상태(SQLite)에 활성 문서와 읽기 위치, 대기 중인 이어 읽기를 저장한다. 실행 때마다 다시 검증(삭제·수정·권한·워크스페이스)하고, 승인으로 해석하지 않는다. 실모델 UAT에서 "계속"에 읽지 않은 페이지를 지어내는 결함을 찾아 교정했다(§7) |
| WP-05 오류 계약·복구 | **종결** | 새 오류 코드 5종, 같은 실패의 반복 차단, 권한 거부 대상의 우회 차단 |
| WP-06 Vision | **기능 종결 / 운영 설정 미결** | `workspace_view_page`(해당 페이지만 렌더링, crop, 근거 연결). 운영 Gateway가 소켓 전용이라 배포 시 Vision은 `vision_unavailable`로 표시됨(§4) |
| WP-07 UAT | **자동 회귀 종결 / 실모델 UAT 실행** | UAT-01~09를 단위·통합 테스트로 고정. QA 브리지를 넓혀 실모델로 6개 시나리오 실행, 핵심 시나리오 통과(§7) |
| Admin→Beta 통합 | **코드 종결** | 정본 앱을 `hd2ai-beta/`로 이동하고 매니페스트·SSO·admin-auth·nginx에서 Admin 제거. 운영 적용은 배포 단계 |
| Gateway Admin Route | **도구·리허설 종결** | `retire_route.py`. 운영 정책 복사본으로 리허설해 Admin Route·Profile·Caller 3개만 제거됨을 확인 |
| Console 결함 3건 | **종결** | 500을 403으로, 실패·부분 완료 표시 교정, 320px 넘침 0 (Playwright 실측) |
| 시간순 대화 UI, 파일 CRUD | **종결** | 도착 순서 타임라인과 [계속] 버튼, 이동·휴지통 우선 삭제·편집 저장(충돌 방지). E2E 확인 |

## 2. 검증

- **Pi 실기(ARM64), QA 계정 `hd2ai-beta-qa`, 운영 상태 불변 확인**
  - AGCore 1161 passed, AGTools 159 passed, Gateway 91 passed.
  - AGCore 실패 12건은 모두 "샌드박스가 없는 호스트"를 전제로 한 MCP 테스트다. Pi에는 동작하는 bwrap이 있다. 같은 실행에서 운영 Pi의 MCP stdio 실행 결함(venv와 merged-usr)을 발견해 수정했다.
- **운영 venv 호환성**: §6 참조.
- **Mac**
  - AGCore 987 passed. 남은 29건은 macOS에 bwrap/unshare가 없어서 생기는 것이다.
  - AGTools 159, Gateway 88(나머지 2건은 macOS 소켓 테스트), HD2AI 190/190과 tsc 통과.
- **브라우저 E2E 11/11**
  - 세 폭(데스크톱, 390px, 320px)에서 채팅과 가로 넘침 없음
  - 미지원 추론 요청 시 한국어 안내(내부 URL 없음)
  - 중복 전송 시 실행 1회
  - 오프라인 전송 시 안내와 입력 복원, 재연결 후 재전송
  - 새로고침 복원
  - PDF·XLSX 첨부
  - 탐색기 이동, 휴지통, 영구 삭제, 편집·저장, 충돌 시 저장 거부
  - Office 다운로드
- **E2E가 찾은 결함(수정 완료)**
  - 추론 "끔" 설정이 새로고침 후 `medium`으로 돌아가던 문제
  - 런 오류에 httpx 원문과 내부 Gateway URL이 노출되던 문제
  - 스트리밍 Gateway 오류 본문을 읽지 않아 안내가 일반 문구로 바뀌던 문제

## 3. 미검증 항목과 사유

| 항목 | 사유 | 다음 단계 |
|---|---|---|
| 운영 Beta Route 실모델 UAT | QA Route(같은 모델)로 실행했다(§7). 운영 Route 자체는 배포 전이라 미실행 | 배포 직후 `tests/uat_live/run_pi_uat.py`를 Beta Route로 실행 |
| 운영 Vision | QA 환경에서는 TCP→소켓 중계로 Vision이 동작함을 확인(UAT-05). 운영 AGTools는 HTTP URL만 지원하고 운영 Gateway는 소켓 전용 | Vision 운영 설정 결정(§4) |
| 워크플로 승인·재개 E2E | 릴리스가 워크플로 플래그 off로 나간다(현행과 동일) | 플래그를 켤 때 함께 검증 |
| Safari·Firefox | 이번 E2E는 Chromium만 실행 | — |

## 4. 남은 이슈와 Backlog

1. **Vision 운영 설정**: AGTools `GatewayVisionAnalyzer`는 HTTP URL만 지원하고 운영 Gateway는 Unix 소켓만 연다. 배포 후 Vision은 `vision_unavailable`로 표시되며, 지어낸 설명은 내지 않는다.
2. **OCR 미설치**: 운영 venv에 `pytesseract`가 없다. 스캔 PDF는 `text_not_available`로 안내된다.
3. **Gateway 신규 설치 기본 Route** *(Backlog)*: `SEED_ROUTES`에 `hd2ai-admin`이 남아 있다. 테스트가 이 Route를 표준으로 써서 이번에는 유지했다.
4. **Gateway `reasoning_available` 미제공**: 화면이 추론 지원 여부를 자동으로 판단하지 못한다. 운영 Beta 모델은 추론을 지원해 영향이 없다.
5. **과거 Server-HQ 스크립트**: Admin을 언급하는 과거 릴리스·점검 기록 스크립트는 기록으로 남겼다. Admin을 다시 설치하는 스크립트와 템플릿은 삭제했다.
6. **기존 Admin 브라우저 기록**: IndexedDB `hd2lab-prod-db`에 남은 Admin 대화 기록은 Beta에서 보이지 않는다(서버 데이터가 아님).
7. **Pi MCP 호스트 테스트 12건**: "샌드박스가 없는 호스트"를 전제로 작성된 테스트다. bwrap이 있는 호스트용 기대값으로 나누는 작업이 필요하다.
8. **trajectory 오염 304행**: 2026-11-30 사고로 생긴 행(seq 822~1125)이다. append-only 보호 때문에 삭제하지 않고 기록으로 남겼다.

## 5. 2026-11-30 운영 상태 오염 사고 (종결)

- `pi` 계정으로 테스트를 실행하다가 운영 `tool_policy.json`, `runtime_config.json`, `trajectory.db`가 바뀌었다. 같은 날 복구했다. 도구 목록은 재시작해 다시 동기화했고, runtime config는 메모리 값을 저장해 복원했다.
- 재발 방지 조치는 세 가지다.
  - QA 계정 전용 실행
  - `conftest`에 운영 경로 쓰기 가능 시 실행을 거부하는 가드를 넣고 모든 경로를 고정
  - AGENTS.md에 규칙 기록
- 이후 모든 Pi 실행에서 실행 전후 운영 파일 mtime이 같음을 확인했다.

## 6. 운영 venv 호환성

운영 venv `/opt/hd2lab-agcore-venv`를 **읽기 전용으로** 써서 QA 계정으로 RC 코드를 회귀했다(venv는 수정하지 않음).

| 저장소 | 결과 | 실패 원인 |
|---|---|---|
| AGCore | 1157 passed, 16 failed, 4 errors | XLSX 엔진·시나리오 B 8건(`openpyxl` 없음), 나머지 12건은 §2의 MCP 호스트 전제 테스트 |
| AGTools | 4 errors | XLSX 파서 픽스처(`openpyxl` 없음) |

- 운영 venv에 없는 패키지는 `openpyxl`, `pytesseract` 두 개다. 다른 패키지의 마이너 버전 차이는 회귀에 영향이 없었다.
- 따라서 배포 시 venv 변경은 `openpyxl` **추가 한 줄**로 충분하다(`DEPLOYMENT_AND_ROLLBACK.md` §2-2). `pytesseract`는 설치하지 않는다(OCR은 §4-2 Backlog).
- 공유 venv이므로 AGCore Public(:8201)에도 패키지가 하나 추가된다. Public 코드는 `openpyxl`을 import하지 않는다.

## 7. 실모델 UAT (Pi, QA Route, 2026-12-01)

**환경**: QA 계정 `hd2ai-beta-qa`, QA Route `hd2ai-beta-qa`(모델 `nvidia/nemotron-3.5-super-vl-120b-a12b`, Vision 지원),
RC 코드의 AGCore/AGTools를 QA 상태 폴더에서 실행. 운영 Gateway·AGCore·데이터는 건드리지 않았다.

**QA 테스트벤치 확장(QA 전용)**
- QA 전용 preset의 컨텍스트·출력 한도를 10000/1024에서 65536/8192로 늘렸다. 다른 10개 Profile은 그대로다. 백업: `/var/backups/hd2lab/wo-int03-qa-bridge-20261201T070839/`.
- QA 브리지는 원본(`qa-code-c2c5bf9`)을 그대로 두고 복사본에 한도만 넓혔다. 적용은 systemd drop-in `90-wo-int03-wide.conf` 하나로 했고, 지우면 원래대로 돌아간다. 패치 내용은 저장소에 넣지 않았다.

**러너 결함(제품 결함 아님) 3건을 먼저 교정했다**
- 대화에 묶인 런을 `conversation_id` 없이 조회해 404가 났다.
- `admiral` 역할로 호출해 관리자 허용 범위가 없는 테스트 스택에서 조회가 막혔다(설계대로 동작). 일반 사용자 역할로 바꿨다.
- HD2AI 화면은 최근 16개 메시지를 `history`로 보내는데 러너는 빈 배열을 보냈다. 화면과 같게 맞췄다.

**실모델로만 드러난 제품 결함과 교정** (`ce79c08`)

| 결함 | 증상(실측) | 교정 |
|---|---|---|
| 페이지 단위로 읽으면 이어 읽기 위치가 남지 않음 | `page_range=1`을 읽은 뒤 "ㅇㅇ"에 도구 호출 없이 2페이지 내용을 지어냄("신제품 X1…") | 읽은 범위 뒤의 첫 미독 페이지를 대기 위치로 저장. 파일이 바뀌면 지움 |
| 지시문만으로는 지어내기를 막지 못함 | 지시를 넣고 위치를 옮겨도 같은 증상(2회 재현) | 사용자가 이어 읽기를 수락하면 **첫 모델 호출만** 도구 호출을 강제(문서 참조와 같은 기존 `tool_choice=required` 경로) |
| 파일이 바뀐 뒤 "계속"이 오면 위치가 무효화되어 강제가 풀림 | 3페이지 내용을 지어냄("온도, 압력, 전압") | 바뀐 파일을 처음부터 다시 읽도록 안내하고 같은 강제 적용 |
| 본문 분석에 Vision을 먼저 씀 | 텍스트로 읽을 수 있는 3페이지를 렌더링해 Vision으로 읽음 | 도구 설명에 우선순위 명시(본문은 `read_file`, Vision은 그림·스캔만) |

**결과**: 최종 실행 증거는 `evidence/pi-uat-final.json`이다(SHA-256 `db4bcdeb…590c`, 38초). 교정 전 1회차부터 최종까지 모두 7회 실행했다.

| 시나리오 | 최종 | 판정 | 근거 |
|---|---|---|---|
| UAT-02 "ㅇㅇ" 이어 읽기 | PASS | **통과** | 1페이지를 읽고 제안한 뒤 "ㅇㅇ"에 `page_range=2`를 실제로 읽음. 내용 정확("목차: 1 안전성, 2 성능, 3 그림"), 파일을 다시 찾지 않음. 교정 후 3회 연속 통과 |
| UAT-07 대화 중 파일 변경 | PASS | **통과** | 바뀐 파일을 다시 읽어 정확한 3페이지 내용을 답함. 이전 커서를 재사용하지 않음. 이전 판정식은 항상 통과하던 무의미한 식이라 교정함 |
| UAT-05 PDF 그림 분석 | PASS | **통과** | 5페이지만 렌더링해 Vision으로 막대그래프·Q1~Q4 축을 설명. 수치가 없는 막대는 "표시되지 않음"으로 답함(지어내지 않음). 7회 모두 통과 |
| UAT-09 재시작 후 복원 | CHECK | **통과(동작 정상)** | 최종 회차에서는 모델이 첫 턴에 5쪽 전체를 읽었다. 재시작 후 "이미 끝까지 읽었다"고 정확히 답했다. 5회차에서는 재시작 후 4~5페이지를 실제로 이어 읽었다. CHECK는 픽스처가 짧아서 생긴 판정 한계다 |
| UAT-01/03 원본 PDF 3페이지 분석 | CHECK | **조건부 통과** | 본문 수치(0.31mA, 120MΩ)와 인쇄 페이지 번호 "1"(물리 3페이지, 라벨 체계 i,ii,1…)을 정확히 답함. 다만 모델이 텍스트 읽기 대신 Vision을 고름. 비용이 큰 경로이지만 결과는 정확하다 |
| UAT-04 검색→정독 | CHECK | **조건부 통과** | 수치(1,250건/분, 180ms)는 7회 모두 정확. 1·5회차는 검색 후 정독, 다른 회차는 문서가 짧아 전체를 읽거나 검색 스니펫으로 답함. 모델 선택의 편차다 |

**남은 관찰(Backlog)**
- UAT-01/04는 모델의 도구 선택 편차다. 프롬프트·도구 설명 조정으로 줄일 수 있지만 강제하지 않았다(범위 확대 금지).
- 운영 Route(`hd2ai-beta`)로는 배포 직후 같은 러너로 한 번 더 확인한다.

**교정 후 회귀** (`ce79c08`)
- Pi(QA 계정): 1009 passed, 161 skipped. 실패 12건은 §2의 호스트 전제 MCP 테스트와 같은 세트다.
- Mac: 992 passed. 실패 29건은 macOS 전용으로 기준선과 같다.
- 운영 AGCore 상태 파일(`tool_policy.json`, `runtime_config.json`, `trajectory.db`)의 mtime은 11-30 복구 시각 그대로다. `gateway.json`의 12-01 07:08 변경은 위 QA preset 확장이고, 백업이 있다.
- AGCore 릴리스 산출물을 `AGPilot0005-ce79c08.tar.gz`로 다시 만들었다(SHA-256 `4818aaa4…0519`). 이전 `130dfb0` 산출물은 대체됐다.

## 8. Beta 운영 배포 결과 (2026-12-01 08:18~09:40 KST)

**백업**: `/var/backups/hd2lab/wo-int03-rc1-20261201T081818/` (root 0700, `MANIFEST.txt`에 파일별 SHA-256).
산출물 6개의 SHA-256을 로컬과 Pi에서 모두 대조했다.

| 단계 | 결과 |
|---|---|
| venv | `openpyxl 3.1.5` + 의존성 `et_xmlfile 2.0.0`만 추가. 기존 패키지 변경 없음(`pip freeze` 비교) |
| AGCore | `/var/www/releases/agcore/wo-int03-rc1-ce79c08`, drop-in `90-wo-int03-rc1.conf` + `agcore-wo-int03-rc1.env`. 기본 Gateway Route·토큰을 `hd2ai-beta`로 전환(Admin 토큰 미사용 확인) |
| AGTools | `/var/www/releases/agtools/wo-int03-rc1-efb25d1`, drop-in `90-wo-int03-rc1.conf` |
| 도구 정책 | `beta-r2`에 `workspace_view_page` 추가, `service_bindings`에서 `hd2ai-admin` 제거 |
| HD2AI | `2026.12.01.1`을 beta 채널에 지정(previous `2026.11.27.10`), 서빙 해시 `7099faf5…` 확인 |
| Admin 제거 | nginx 4개 교체(`nginx -t` 통과), admin-auth·admin-shell 교체, SSO `hd2ai` 등록 해제. `/admin/hd2ai/` 308, Admin API·문서 410 |
| Legacy Adapter | `hd2chatbot` disable, Admin Route drop-in 백업으로 이동 |
| Gateway | `retire_route.py`: Route·Profile·Caller `hd2ai-admin`만 제거(rev 138→140). Beta로 복사할 값 없음(이미 동일 preset 체인). 다른 Route·Profile·Preset 불변. Admin 토큰 파일은 백업으로 이동 |
| Vision | `hd2lab-ai-gateway-loopback.socket`(127.0.0.1:18210 → Gateway 소켓, `systemd-socket-proxyd`, DynamicUser) + AGTools drop-in `91-wo-int03-vision.conf`(Route `hd2ai-beta`, 토큰은 root 0600 env 파일) |
| 잔류 QA 프로세스 | 11-30 pytest가 남긴 가짜 Gateway 2개(`pi`, `/home/pi/AGWS`)를 확인 후 종료. systemd QA 테스트벤치는 유지 |

**배포 중 이슈(즉시 교정)**: `retire_route.py`가 저장하면서 `gateway.json`과 `gateway.previous.json`의 소유자를 root로 바꿨다. 같은 분 안에 `hd2lab-ai-gateway`로 되돌렸다. 도구 개선은 Backlog.

**운영 실사용 검증 (Beta, SSO 세션, 실모델 `nemotron-3.5-super-vl`)**

| 항목 | 결과 |
|---|---|
| 일반 대화 | 통과. 시간순 타임라인, 도구 호출 후 정확한 답 |
| PDF 직접 읽기(UAT-01/03) | 통과. `workspace_read_file`로 3쪽을 읽음(Vision 아님). 수치와 인쇄 쪽 번호 "1" 정확 |
| 멀티턴 "ㅇㅇ"(UAT-02) | 통과. 2쪽을 실제로 읽음("목차…", 인쇄 쪽 "ii"). 지어내기 없음 |
| 검색→정독(UAT-04) | 조건부 통과. 수치와 출처(물리 4쪽, 인쇄 2쪽) 정확. `search_text`가 못 찾자 원본 직접 읽기로 답함 |
| Office 읽기 | 통과. XLSX 달성률(Q3 106.7%, Q4 72% 미달), DOCX 결정사항, PPTX 슬라이드 정확 |
| Office 생성 | 통과(다운로드). `docx.from_markdown`으로 DOCX 37KB 생성, 다운로드 정상 |
| Vision | 통과. PDF 5쪽 그림과 PNG를 실제로 보고 색·막대 높이 순서(Q3>Q2>Q4>Q1) 정확 |
| AGCore Console | 통과. Agent 모드 도구 2개 실행, 활성 도구 33, Route 목록에서 `hd2ai-admin` 사라짐, 320px 넘침 0 |
| 로그 | 배포 이후 AGCore·AGTools·admin-auth·Gateway에 5xx·Traceback 0건 |

**배포와 무관한 기존 장애**: Public `/HD2AI/`가 "기동 실패"를 표시한다. `/HD2AI/api/v1/status·readiness`가 연결하는 `hd2chatbot-public`이
2026-11-26 12:18에 SIGTERM으로 멈춘 뒤 재기동되지 않았다(같은 502가 11-27~29, 12-01 06:06에도 기록됨). 이번 배포는 이 서비스와 Public 번들을 바꾸지 않았다.

**Backlog 추가**
1. 워크스페이스 색인기는 XLSX·이미지를 색인하지 않는다(`unsupported_media_type`, 배포 전과 동일). 탐색기에 FAILED로 보이지만 직접 읽기·Vision은 동작한다.
2. DOCX 생성 결과는 다운로드 링크로 제공되고 워크스페이스에는 저장되지 않는데, 모델 답변은 "저장했다"고 말한다.
3. 도구 선택 편차: 절대 경로를 먼저 보냈다가 상대 경로로 재시도, 이어 읽기 때 파일 재탐색, `docx.to_markdown` 오선택(404 후 복구), 색인 검색(`workspace_retrieve`) 대신 `search_text`.
4. `retire_route.py` 저장 시 파일 소유권 보존.
5. 릴리스에 포함된 `data/trajectory.db`(통합 브랜치에서 추적 중인 테스트 산출물, 운영에서는 미사용).
