# Known Limitations (WO-R3.2)

R3.1의 목록(`docs/r31/KNOWN_LIMITATIONS.md`) 중 R3.2에서 해소된 항목은 지우고, 남은 항목과 새로 확인된 제약만 적습니다.

## R3.1 대비 해소

| R3.1 항목 | R3.2 |
|---|---|
| `AGCORE_GATEWAY_ROUTE` 기본값이 폐기된 `hd2ai-admin` | 기본값 없음. 테스트 Route는 Fixture(`agcore-test`) |
| macOS 회귀 실패 23+2건 | 0건. 실결함 2건(Python 3.13 실행 파일 거부, sandbox-exec 프로파일이 모든 Python 자식 종료) 교정, 나머지는 테스트 전제 분리 |
| Windows·Linux x86_64 미검증 | 검증 (`PLATFORM_MATRIX.md`) |
| OCR 미검증 (tesseract 없음) | macOS·Linux x86_64에서 한국어·영어 스캔 문서 검증. 업로드·리더 양쪽 OCR 결함 교정 |
| 실모델 다단계 Workflow 미검증 | Pi QA Route에서 W1~W5 검증. 실모델 결함 3건 교정 |
| UAT-09 판정 한계(첫 턴에 문서를 다 읽음) | 24쪽 문서로 재시작 후 이어 읽기 확정 |

## 남은 제약

| 항목 | 상태와 영향 |
|---|---|
| Windows stdio MCP | 미지원(fail-closed). 읽기 제한 샌드박스·프로세스 그룹이 없어 개발용 opt-in도 거부. HTTP MCP 사용 |
| Windows OCR | 코드 경로는 OS 무관(Tesseract 실행 파일 호출)이나 Windows 러너에 Tesseract가 없어 미검증 |
| 운영 Pi OCR | tesseract 미설치 → `ocr: unavailable`. 설치는 운영 작업(`DEPLOYMENT_NOTES.md` §2) |
| OCR 정확도 | 흐림·기울기가 있는 합성 스캔에서 짧은 제목 일부가 오인식(예: "B 성능" → "8 ads"). 본문 수치·핵심어는 검색·정독에 충분. 원본 위치(쪽)는 항상 정확 |
| BYOK 상용 Provider | x86_64·Windows·macOS에서는 OpenAI 호환 스크립트 Provider로 사용자 키 경로를 검증. 상용 Provider 키로 실행하지 않음(러너는 `--provider-url`로 지원) |
| 실모델 Workflow 계획 품질 | QA 모델은 W1/W2 요청에 유효한 계획을 냈으나, 모델이 계획 계약을 따르지 않으면 결정적 Planner로 대체되고 `planner_source: deterministic_fallback`으로 보고됨. 결정적 체인은 쓰기 경로·내용을 추론하지 못함(쓰기 단계는 명시 계획 필요) |
| Recovery 후 재시도 | W4에서 AGTools가 얼어 있던 요청이 해제 후 완료될 수 있어, 사람이 `retry`를 고르면 산출물이 1개 더 생길 수 있음(측정: `agtools_documents_created`). 런타임은 자동 재시도하지 않고 사람에게 결정을 넘김(설계대로) |
| Windows Gateway 키 파일 보호 | POSIX 0600 대신 사용자 프로필 디렉터리 ACL에 의존 |
| macOS UDS 경로 | 104바이트 제한 |
| AGCore JSON 업로드 한도 | `AGCORE_MAX_REQUEST_BODY_BYTES` 기본 2MB(base64 JSON). 큰 스캔 PDF는 multipart 업로드 또는 한도 조정 |
| 남은 HD2Lab 식별자 | `hd2ai-public` 테넌트 매핑, `AGCORE_BETA_GATEWAY_TOKEN_FILE`용 `hd2ai-beta` Route 이름이 코드에 남아 있음(운영 호환). 설정하지 않으면 동작에 영향 없음 |
| HD2AI | R3.2 변경 없음(R3.1 `c4a22f9`) |

## 모델 동작 편차 (Backlog, R3.1과 동일)

파일을 이미 알 때 `workspace_find_files` 재호출, 본문 분석에 Vision 선택, 검색 도구 선택 편차. UAT-09 턴 1에서도 `workspace_find_files`를 먼저 호출했습니다.
