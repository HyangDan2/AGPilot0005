# R4 Downstream Integration Guide (WO-R3.1 엔진 기준 형상)

R4(Desktop BYOK, AgentWorks, Coding Agent)는 이 문서의 계약만으로 엔진을 조립합니다. 엔진 코드에 제품 값을 넣지 않습니다.

## 1. 구성 요소와 연결

```
UI ──HTTP──▶ AGCore (:8200)  ──HTTP──▶ AGTools (:8006)        문서 파싱·지식·Office·Vision 중계
                 │                         │
                 └──UDS/HTTP──▶ AI Gateway ◀┘ (Vision은 HTTP URL 필요: §4)
```

| 구성 요소 | 저장소 | 기준 SHA | 역할 |
|---|---|---|---|
| AGCore | AGPilot0005 | `RELEASE_MANIFEST.json` | 에이전트 런타임, 워크스페이스, 도구, 대화 상태 |
| AGTools | AGPilot0006 | 〃 | 문서 엔진(PDF/DOCX/XLSX/PPTX/이미지), 지식 저장소, Vision 분석 |
| AI Gateway | AGPilot0010 | 〃 | Provider 인증, Route/Profile, Fallback, 스트리밍, 임베딩 |

## 2. 반드시 지정할 설정 (서버 배포 기본값이 들어 있는 항목)

| 변수 | 서버 기본값 | Desktop에서 |
|---|---|---|
| `AGCORE_STATE_DIR` | `/var/lib/hd2lab-agcore` | 사용자 데이터 폴더(예: `~/Library/Application Support/<app>/agcore`) |
| `AGCORE_GATEWAY_ROUTE` | `hd2ai-admin` (폐기된 Route, 테스트 호환용으로만 남음) | 제품의 Route 이름 |
| `AGCORE_GATEWAY_SOCKET` 또는 `AGCORE_GATEWAY_URL` | `/run/hd2lab-ai-gateway/api.sock` | Gateway 전송 방식에 맞게 |
| `AGCORE_CORS_ALLOW_ORIGINS` | 서버 도메인 | Desktop 셸 origin |
| `DOCUMENT_SERVICE_TOKEN` (AGTools) / `AGCORE_AGTOOLS_TOKEN` (AGCore) | **없음** (미설정 시 AGTools가 모든 인증 거부) | 설치 시 무작위 생성해 두 쪽에 같은 값 |
| `KNOWLEDGE_VISION_GATEWAY_URL/ROUTE/TOKEN` (AGTools) | 없음 (미설정 = Vision 미구성으로 정직 보고) | Vision을 쓸 때 |
| `HD2_DATA_DIR` (AGTools) | 저장소 내 `data/` | 사용자 데이터 폴더 |

전체 목록(169개)은 `CONFIG_SURFACE.md`에 있습니다.

## 3. 서비스 정체성과 격리

- AGCore 호출은 신뢰 프록시 헤더(`X-HD2Lab-User/Service/Tenant/Role`, `X-Trusted-Proxy-Secret`)로 호출자를 밝힙니다. Desktop 셸이 이 프록시 역할을 하며, 비밀 값은 설치 시 생성합니다.
- `admin/admiral` 역할은 관리자 허용 범위가 설정된 경우에만 다른 사용자의 자원을 봅니다. 일반 사용은 `user` 역할입니다.
- 워크스페이스·대화·첨부는 `(tenant, owner, service)`로 격리됩니다(R31 qualification에서 검증).

## 4. Gateway 전송 계약

- AGCore → Gateway: Unix 소켓(`AGCORE_GATEWAY_SOCKET`) 또는 HTTP(`AGCORE_GATEWAY_URL`).
- AGTools → Gateway (Vision): **HTTP URL만** 지원합니다. 소켓 전용 Gateway에는 로컬 중계를 둡니다. 운영은 `systemd-socket-proxyd`(127.0.0.1:18210 → api.sock)를 쓰고, Desktop은 Gateway를 127.0.0.1 TCP로 직접 기동하면 중계가 필요 없습니다. 엔진은 systemd나 특정 경로에 의존하지 않습니다.
- 신규 설치 Gateway 정책에는 폐기된 `hd2ai-admin` Route가 없습니다(WO-08).

## 5. 파일 Capability 계약 (WO-01)

워크스페이스 파일 정보의 `capabilities`:

| 키 | 값 | 의미 |
|---|---|---|
| `direct_read` | `supported` / `vision_only` / `unsupported` | 원본을 텍스트로 읽을 수 있는지 |
| `text_index` | `ready` / `pending` / `stale` / `failed` / `not_applicable` / … | 키워드 색인 |
| `vector_index` | `ready` / `failed` / `disabled` / `not_applicable` / … | 임베딩 |
| `vision` | `supported` / `not_applicable` | 페이지·이미지를 볼 수 있는 형식인지(실제 모델 가용성은 호출 결과 `vision_unavailable`로) |
| `ocr` | `available` / `unavailable` / `not_applicable` | 배포에 OCR 엔진이 있는지(`AGCORE_OCR_AVAILABLE`) |

색인 상태 `SKIPPED`는 "정상 파일이지만 텍스트 색인 대상 아님"입니다. UI는 이를 오류로 표시하지 않습니다.

## 6. Office Artifact 계약 (WO-04)

- 생성: `workspace_create_document(path, blocks, sheet_name?)`. 수정: `workspace_update_document(file_id|path, operations, output_path?, expected_revision?)`.
- 결과 `saved: true`는 **저장 후 다시 읽어 해시가 같을 때만** 반환합니다. 실패는 `saved: false`와 `reason`(예: `revision_conflict`, `invalid_document`, `engine_invalid_request`, `use_update_document`)입니다.
- 원본 보존: 같은 경로 덮어쓰기는 승인(`overwrite`+`confirm_overwrite`)이 필요하고, 기본은 `output_path`로 새 파일을 만듭니다.
- 텍스트 쓰기 도구로 `.docx/.xlsx/.pptx/.pdf/이미지`를 만들 수 없습니다(`binary_format_requires_document_tool`).
- 런타임은 답변의 "저장했다"는 주장을 검증하고, 근거가 없으면 `partial` + `unverified_save_claim`으로 정정합니다.

## 7. 플랫폼

`PLATFORM_MATRIX.md`를 따릅니다. 특히 Windows에서는 stdio MCP를 쓸 수 없습니다(샌드박스 없음 → 엔진이 거부).

## 8. 배포 산출물

`RELEASE_MANIFEST.json`의 산출물(tar.gz)과 SHA-256을 사용합니다. 산출물에는 테스트 DB, trajectory, 테스트 Credential이 들어가지 않습니다(WO-09, `git archive` + `.gitignore`). 의존성은 `requirements.lock`(AGCore), `constraints-r21.lock`(AGTools)으로 고정합니다.
