# WO-INT-03 + WO-UAT-01 — Beta 배포·롤백 절차 (RC: wo-int03-uat01-rc1)

> 이 문서는 **배포 준비물**이다. 실행은 최종 배포 승인 후 한다. main 병합은 범위 밖이다.
> 대상 호스트: `hyogidevrsp`(Raspberry Pi, ARM64). 운영 서비스 30여 개가 함께 돌고 있다.
> 산출물과 SHA-256은 `RELEASE_MANIFEST.json`에 있다.

## 0. 영향 범위

| 구성요소 | 변경 | 함께 영향받는 것 |
|---|---|---|
| AGCore `hd2lab-agcore` (:8200) | R2 hotfix08b → R3 후보 `ce79c08` | `/admin/agcore` 콘솔, HD2AI Beta |
| AGTools `hd2lab-agtools` (:8006) | budget-search-20261124-r1 → R3 후보 `efb25d1` | **Public `/HD2AI/documents`도 같은 서비스** |
| 공유 venv `/opt/hd2lab-agcore-venv` | `openpyxl` **추가만** | AGCore Public(:8201)도 같은 venv. 기존 패키지 버전은 바꾸지 않는다 |
| HD2AI 프런트 | Beta 채널에 `2026.12.01.1` 지정 | Public 지정은 바꾸지 않는다 |
| nginx | Admin 경로 정리(308/410), `/admin/agcore` 서비스 고정 | `nginx -t` 후 reload (모든 사이트에 순간 영향) |
| admin-auth | `admin` 릴리스 프로필 제거 코드 | SSO 서비스 재시작 |
| SSO DB | `admin_services`에서 `hd2ai` 등록 해제 | — |
| Gateway | **코드 배포 없음.** 정책에서 `hd2ai-admin` Route·Profile·Caller만 제거(`retire_route.py`) | 다른 Route·Profile·Credential 불변 |
| 그대로 | AGCore Public(:8201), 다른 `hd2lab-*` 서비스, Gateway 코드 | — |

## 1. 사전 백업 (모두 `/var/backups/hd2lab/wo-int03-rc1-<ts>/`)

1. `/var/lib/hd2lab-agcore/` — SQLite는 `sqlite3 .backup`으로(실행 중 일관성), 그 외 파일은 복사.
2. `/etc/hd2lab-agcore/`, `/etc/systemd/system/hd2lab-agcore*.service*`, `hd2lab-agtools.service*`, `hd2chatbot.service*`.
3. `/etc/nginx/snippets/{lmpilot-sso-server,hd2ai-releases,hd2ai-agtools-server,hd2lab-ag-server}.conf`.
4. `/usr/local/lib/hd2lab-admin/` (admin-auth 코드), `/var/lib/hd2lab-admin/auth.sqlite3`(`.backup`), `hd2ai-releases/catalog.json`.
5. `/home/pi/webserver/HD2chatbot/gateway/gateway.json`, `/etc/hd2lab-ai-gateway/callers.json`, `/etc/hd2lab-ai-gateway/hd2ai-admin.token`.
6. AGTools 데이터 `HD2_DATA_DIR`(현행 값 확인 후 복사).
7. 백업 목록과 각 파일 SHA-256을 `MANIFEST.txt`로 남긴다.

## 2. 배포 순서

1. **산출물 반입**: 로컬에서 `AGPilot0005-ce79c08.tar.gz`, `AGPilot0006-efb25d1.tar.gz`를 올리고 SHA-256을 대조한 뒤,
   `/var/www/releases/agcore/wo-int03-rc1-ce79c08`, `/var/www/releases/agtools/wo-int03-rc1-efb25d1`에 푼다.
2. **venv**: `/opt/hd2lab-agcore-venv/bin/pip install 'openpyxl>=3.1.5,<3.2'` 한 줄만 실행한다(다른 버전 변경 금지).
3. **AGCore 설정**
   - drop-in으로 `WorkingDirectory`와 `PYTHONPATH`를 새 릴리스로 바꾼다. 지금 `PYTHONPATH`는 존재하지 않는 `r2-beta-20261127-hf4`를 가리키므로 함께 정리한다.
   - 기본 Gateway Route를 `hd2ai-beta`로 바꾼다. `AGCORE_GATEWAY_ROUTE=hd2ai-beta`로 하고, 기본 토큰은 `/etc/hd2lab-ai-gateway/hd2ai-beta.token`을 쓴다. 지금 `/etc/hd2lab-agcore/gateway-token`은 Admin Route Credential과 같은 값이다.
   - `AGCORE_DURABLE_ANALYSIS_SERVICES=hd2ai-beta`로 둔다(`hd2ai-admin` 제거).
   - `AGCORE_CONVERSATION_STATE_DB=/var/lib/hd2lab-agcore/conversation_state.db`를 명시한다(기본값과 같은 위치).
   - `AGCORE_ALLOW_MOCK_FALLBACK=false`는 이미 설정돼 있다.
4. **도구 정책**(운영 파일, AGCore 정지 상태에서 편집)
   - `beta-r2` 프로필의 `tools`에 `workspace_view_page`를 추가한다.
   - `service_bindings`에서 `hd2ai-admin`을 제거한다. `admin-full` 프로필 자체는 남긴다.
5. **AGTools 설정**: drop-in으로 `WorkingDirectory`와 `PYTHONPATH`를 새 릴리스로 바꾼다. Vision 설정은 추가하지 않는다(§5 참고).
6. **재시작**: `systemctl restart hd2lab-agtools`를 먼저 하고, 그다음 `hd2lab-agcore`를 재시작한다. 헬스와 로그를 확인한다.
7. **HD2AI 프런트**: `hd2ai_release.py publish`로 `hd2ai-2026.12.01.1.zip`을 올리고 **beta 채널에만** 지정한다. 지정은 previous 체인으로 기록된다.
8. **Admin 제거(엣지)**
   - nginx 스니펫 4개를 Server-HQ PR #8 버전으로 교체한다. `nginx -t`가 통과하면 reload한다.
   - admin-auth 코드를 교체하고 SSO 서비스를 재시작한다.
   - `service_registry.py unregister hd2ai`를 실행한다(DB 백업 후).
   - 카탈로그의 `admin` 지정은 남겨 둔다. 코드가 무시하므로 해가 없고, 지우면 롤백만 어려워진다.
9. **Gateway 정리**(AGCore가 Beta Route로 옮겨간 뒤)
   - Gateway 로그에서 `hd2ai-admin` 호출이 더 이상 없는지 확인한다.
   - `retire_route.py --route hd2ai-admin --successor hd2ai-beta`를 dry-run으로 실행해 결과를 기록하고, 이어서 `--apply`를 실행한다.
   - `hd2chatbot.service`는 `disable`하고, drop-in과 `hd2ai-admin.token`은 백업 폴더로 옮긴다.
10. **배포 후 검증**
    - `/admin/hd2ai/`가 308로 리다이렉트되고, `/admin/hd2ai/api/v1/status`가 410인지 확인한다.
    - Beta 화면에서 채팅, 첨부(PDF/XLSX), 워크스페이스 탐색기를 확인한다.
    - `/admin/agcore` 콘솔에서 실행이 정상인지, 실패 표시가 맞는지, 모바일에서 넘침이 없는지 확인한다.
    - 실모델 UAT를 실행한다: `tests/uat_live/run_pi_uat.py`를 Beta Route로 돌린다.
    - Public `/HD2AI/` 채팅과 문서 업로드가 그대로인지 확인한다.

## 3. 롤백 (역순, 각 단계 독립)

| 대상 | 방법 | 비고 |
|---|---|---|
| HD2AI 프런트 | admin-auth 카탈로그에서 beta를 `2026.11.27.10`으로 재지정 | 즉시 |
| AGCore | drop-in을 원래대로(작업 폴더 `r2-beta-hotfix08b-4e12f7a`) 되돌리고 재시작 | §1 백업의 상태 DB로 되돌리기 전에는 R3가 추가한 테이블이 남는다. R2 코드는 무시함 |
| AGTools | drop-in을 원래대로(`budget-search-20261124-r1`) 되돌리고 재시작 | 데이터 디렉터리는 공유. R3 지식 저장소 폴더는 R2가 무시 |
| venv | `openpyxl` 제거는 불필요(추가만 했음) | — |
| 도구 정책 | 백업 `tool_policy.json` 복원 | AGCore가 mtime으로 다시 읽음 |
| nginx / admin-auth / SSO DB | 백업 파일 복원 → `nginx -t` → reload / 재시작, `auth.sqlite3` 복원 | Admin 채널이 되살아남 |
| Gateway 정책 | 백업 `gateway.json`, `callers.json`, 토큰 복원 | Gateway는 요청마다 정책을 다시 읽음 |
| hd2chatbot | 드롭인 복원 후 `enable` | 원래 inactive 상태였음 |

## 4. 하지 않는 것

- main 병합, Public AGCore(:8201) 교체, Gateway 코드 교체, venv 기존 패키지 버전 변경.
- 운영 사용자 데이터 이관(Admin 데이터는 trajectory 로그 6건뿐이라 백업만 한다).

## 5. 배포 후에도 남는 제약 (Known Issues에 기재)

- **Vision**: 운영 Gateway는 Unix 소켓만 연다. AGTools Vision은 HTTP URL로 Gateway를 부르므로, 별도 설정 없이 배포하면 Vision은 `vision_unavailable`로 정직하게 표시된다. 운영에서 켜려면 Gateway HTTP 경로나 AGTools 소켓 지원을 결정해야 한다.
- **OCR**: `pytesseract`가 운영 venv에 없다. 스캔 PDF는 Vision이나 OCR 없이 `text_not_available`로 안내된다.
