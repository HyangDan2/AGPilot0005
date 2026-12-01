# 설정 표면 (자동 추출, WO-R3.1)

엔진 코드가 읽는 환경 변수와 기본값입니다. `⚠deployment-specific`은 서버 배포 기본값이라 Desktop 조립에서 반드시 지정해야 하는 항목입니다. 생성: `docs/r31/tools/envsurface.py`.


## AGPilot0005 (140 variables)

| 변수 | 기본값 | 위치 |
|---|---|---|
| `AGCORE_STATE_DIR` | `/var/lib/hd2lab-agcore` | app/config.py ⚠deployment-specific |
| `AGCORE_GATEWAY_TOKEN` | `` | app/config.py |
| `CREDENTIALS_DIRECTORY` | `` | app/config.py |
| `AGCORE_HOST` | `127.0.0.1` | app/config.py |
| `AGCORE_PORT` | `8200` | app/config.py |
| `AGCORE_GATEWAY_URL` | `http://127.0.0.1:8080` | app/config.py |
| `AGCORE_GATEWAY_SOCKET` | `/run/hd2lab-ai-gateway/api.sock` | app/config.py ⚠deployment-specific |
| `AGCORE_GATEWAY_ROUTE` | `hd2ai-admin` | app/config.py ⚠deployment-specific |
| `AGCORE_MAX_TOOL_CALLS` | `16` | app/config.py |
| `AGCORE_MAX_AGENT_STEPS` | `20` | app/config.py |
| `AGCORE_CONTEXT_BUDGET_TOKENS` | `12000` | app/config.py |
| `AGCORE_MAX_TOOL_RESULT_TOKENS` | `2000` | app/config.py |
| `AGCORE_TOOL_TIMEOUT_SECONDS` | `30.0` | app/config.py |
| `AGCORE_RUN_TIMEOUT_SECONDS` | `180.0` | app/config.py |
| `AGCORE_EVIDENCE_ENRICHMENT_LIMIT` | `2` | app/config.py |
| `AGCORE_SYNTHESIS_RESERVE_RATIO` | `0.2` | app/config.py |
| `AGCORE_SERVICE_TOKENS` | `` | app/config.py |
| `AGCORE_ADMIN_SERVICE_TOKENS` | `` | app/config.py |
| `AGCORE_CREDENTIAL_SCOPES` | `` | app/config.py |
| `AGCORE_CREDENTIAL_SECRETS` | `` | app/config.py |
| `AGCORE_TRUSTED_PROXY_IPS` | `127.0.0.1,::1` | app/config.py |
| `AGCORE_TRUSTED_PROXY_SECRET` | `` | app/config.py |
| `AGCORE_CORS_ALLOW_ORIGINS` | `https://hd2lab.duckdns.org` | app/config.py ⚠deployment-specific |
| `AGCORE_ENV` | `development` | app/config.py |
| `AGCORE_MAX_REQUEST_BODY_BYTES` | `str(2 * 1024 * 1024` | app/config.py |
| `AGCORE_ALLOW_MOCK_FALLBACK` | `false` | app/config.py |
| `AGCORE_AGTOOLS_ENABLED` | `true` | app/config.py |
| `AGCORE_AGTOOLS_URL` | `http://127.0.0.1:8006/api/v1` | app/config.py |
| `AGCORE_AGTOOLS_TENANT` | `default_tenant` | app/config.py |
| `AGCORE_AGTOOLS_TOKEN` | `` | app/config.py |
| `AGCORE_AGTOOLS_TIMEOUT_SECONDS` | `10.0` | app/config.py |
| `AGCORE_SQLITE_BUSY_TIMEOUT_MS` | `5000` | app/config.py |
| `AGCORE_DURABLE_ANALYSIS_SERVICES` | `` | app/config.py |
| `AGCORE_ANALYSIS_DIR` | `os.path.join(STATE_DIR, "analysis"` | app/config.py |
| `AGCORE_ANALYSIS_MAX_CHUNKS` | `1000` | app/config.py |
| `AGCORE_ANALYSIS_MAX_MODEL_CALLS` | `500` | app/config.py |
| `AGCORE_ANALYSIS_MAX_SECONDS` | `7200` | app/config.py |
| `AGCORE_ANALYSIS_MODEL_TIMEOUT_SECONDS` | `310` | app/config.py |
| `AGCORE_TASK_MAX_DOCUMENT_CALLS` | `5000` | app/config.py |
| `AGCORE_TASK_MAX_REPLANS` | `2` | app/config.py |
| `AGCORE_TASK_MAX_ANSWER_REPAIRS` | `2` | app/config.py |
| `AGCORE_RUNTIME_ENGINE` | `langgraph_r1` | app/config.py |
| `AGCORE_TRAJECTORY_DB_PATH` | `os.path.join(STATE_DIR, "trajectory.db"` | app/config.py |
| `AGCORE_TRAJECTORY_ENABLED` | `true` | app/config.py |
| `AGCORE_WORKSPACE_ENABLED` | `false` | app/config.py |
| `AGCORE_CANVAS_ENABLED` | `false` | app/config.py |
| `AGCORE_CANVAS_TOOLS_ENABLED` | `false` | app/config.py |
| `AGCORE_WORKSPACE_ALLOWED_SERVICES` | `` | app/config.py |
| `AGCORE_CANVAS_ALLOWED_SERVICES` | `` | app/config.py |
| `AGCORE_KNOWLEDGE_ENABLED` | `false` | app/config.py |
| `AGCORE_KNOWLEDGE_ALLOWED_SERVICES` | `` | app/config.py |
| `AGCORE_TOOL_POLICY_FILE` | `os.path.join(os.environ.get("AGCORE_STAT` | app/tools/policy.py |
| `AGCORE_RUNTIME_CONFIG_PATH` | `os.path.join(os.environ.get("AGCORE_STAT` | app/core/runtime_config.py |
| `AGCORE_SESSION_ATTACHMENT_SERVICES` | `` | app/core/session_attachments.py |
| `ENABLED` | `False` | app/workspace/config.py |
| `DB_PATH` | `` | app/workspace/config.py |
| `STORAGE_ROOT` | `` | app/workspace/config.py |
| `MAX_FILE_BYTES` | `50 * 1024 * 1024` | app/workspace/config.py |
| `MAX_WORKSPACE_BYTES` | `512 * 1024 * 1024` | app/workspace/config.py |
| `MAX_FILES_PER_WORKSPACE` | `5000` | app/workspace/config.py |
| `MAX_WORKSPACES_PER_OWNER` | `50` | app/workspace/config.py |
| `MAX_FOLDERS_PER_WORKSPACE` | `1000` | app/workspace/config.py |
| `UPLOAD_CHUNK_BYTES` | `1024 * 1024` | app/workspace/config.py |
| `SQLITE_BUSY_TIMEOUT_MS` | `5000` | app/workspace/config.py |
| `SERVICE_ISOLATION` | `True` | app/workspace/config.py |
| `BLOCKED_EXTENSIONS` | `.exe,.dll,.so,.dylib,.bat,.cmd,.com,.msi,.scr,.ps1,.sh,.jar,` | app/workspace/config.py |
| `CHUNK_TARGET_TOKENS` | `768` | app/workspace/config.py |
| `CHUNK_MAX_TOKENS` | `1024` | app/workspace/config.py |
| `CHUNK_OVERLAP_TOKENS` | `96` | app/workspace/config.py |
| `INDEX_MAX_PENDING` | `200` | app/workspace/config.py |
| `INDEX_MAX_CONCURRENCY` | `2` | app/workspace/config.py |
| `INDEX_MAX_ATTEMPTS` | `3` | app/workspace/config.py |
| `INDEX_JOB_TIMEOUT_SECONDS` | `300.0` | app/workspace/config.py |
| `INDEX_MAX_CHUNKS_PER_FILE` | `5000` | app/workspace/config.py |
| `AGTOOLS_ENABLED` | `os.environ.get("AGCORE_AGTOOLS_ENABLED",` | app/workspace/config.py |
| `AGTOOLS_URL` | `os.environ.get("AGCORE_AGTOOLS_URL", "ht` | app/workspace/config.py |
| `AGTOOLS_TOKEN` | `os.environ.get("AGCORE_AGTOOLS_TOKEN", "` | app/workspace/config.py |
| `AGTOOLS_TIMEOUT_SECONDS` | `float(os.environ.get("AGCORE_AGTOOLS_TIM` | app/workspace/config.py |
| `PARSER_POLL_INTERVAL_SECONDS` | `0.5` | app/workspace/config.py |
| `PARSER_MAX_WAIT_SECONDS` | `240.0` | app/workspace/config.py |
| `PARSER_CHUNK_FETCH_CONCURRENCY` | `8` | app/workspace/config.py |
| `EMBEDDING_PROVIDER` | `auto` | app/workspace/config.py |
| `EMBEDDING_MODEL` | `local-hash-v1` | app/workspace/config.py |
| `EMBEDDING_DIMENSION` | `512` | app/workspace/config.py |
| `EMBEDDING_BATCH_SIZE` | `32` | app/workspace/config.py |
| `EMBEDDING_MAX_INPUT_TOKENS` | `8000` | app/workspace/config.py |
| `EMBEDDING_TIMEOUT_SECONDS` | `15.0` | app/workspace/config.py |
| `EMBEDDING_URL` | `` | app/workspace/config.py |
| `EMBEDDING_API_KEY` | `` | app/workspace/config.py |
| `EMBEDDING_REMOTE_MODEL` | `text-embedding-3-small` | app/workspace/config.py |
| `EMBEDDING_AUTO_INDEX` | `True` | app/workspace/config.py |
| `EMBEDDING_GATEWAY_URL` | `os.environ.get("AGCORE_GATEWAY_URL", ""` | app/workspace/config.py |
| `EMBEDDING_GATEWAY_ROUTE` | `os.environ.get("AGCORE_GATEWAY_ROUTE", "` | app/workspace/config.py |
| `EMBEDDING_GATEWAY_TOKEN` | `os.environ.get("AGCORE_GATEWAY_TOKEN", "` | app/workspace/config.py |
| `EMBEDDING_CAPABILITY_FILE` | `` | app/workspace/config.py |
| `SEARCH_DEFAULT_TOP_K` | `8` | app/workspace/config.py |
| `SEARCH_MAX_TOP_K` | `50` | app/workspace/config.py |
| `SEARCH_RRF_K` | `60` | app/workspace/config.py |
| `SEARCH_MIN_SCORE` | `0.0` | app/workspace/config.py |
| `CONTEXT_BUDGET_TOKENS` | `int(os.environ.get("AGCORE_CONTEXT_BUDGE` | app/workspace/config.py |
| `CONTEXT_MAX_EXCERPT_TOKENS` | `600` | app/workspace/config.py |
| `REVISION_KEEP` | `3` | app/workspace/config.py |
| `ALLOWED_ROOTS` | `` | app/workspace/config.py |
| `WATCH_ENABLED` | `True` | app/workspace/config.py |
| `WATCH_INTERVAL_SECONDS` | `2.0` | app/workspace/config.py |
| `WATCH_MAX_WORKSPACES_PER_PASS` | `25` | app/workspace/config.py |
| `SCAN_EXCLUDES` | `.git,node_modules,__pycache__,.venv,venv,dist,build` | app/workspace/config.py |
| `SCAN_MAX_ENTRIES` | `20000` | app/workspace/config.py |
| `SCAN_MAX_DEPTH` | `24` | app/workspace/config.py |
| `ALLOW_SOURCE_DELETE` | `False` | app/workspace/config.py |
| `ALLOW_NEW_WORKSPACE_FOLDER` | `True` | app/workspace/config.py |
| `MAX_EVENTS_PER_WORKSPACE` | `5000` | app/workspace/config.py |
| `AGCORE_WORKSPACE_CORS_ORIGINS` | `*` | app/workspace/preview_app.py |
| `AGCORE_WORKSPACE_EMBEDDING_CAPABILITY_FILE` | `` | app/workspace/embedding.py |
| `AGCORE_WORKSPACE_ALLOW_DESTRUCTIVE_TOOLS` | `` | app/workspace/tools.py |
| `AGCORE_OCR_AVAILABLE` | `` | app/workspace/capabilities.py |
| `AGCORE_CONVERSATION_STATE_DB` | `` | app/runtime/conversation_state.py |
| `AGCORE_CANVAS_DATA_DIR` | `` | app/canvas/config.py |
| `AGCORE_CANVAS_DB_PATH` | `` | app/canvas/config.py |
| `AGCORE_CANVAS_WORKSPACE_PROVIDER` | `` | app/canvas/config.py |
| `AGCORE_CANVAS_AI_ADAPTER` | `` | app/canvas/config.py |
| `AGCORE_CANVAS_DEV_PREVIEW` | `False` | app/canvas/config.py |
| `AGCORE_CANVAS_DEV_ADAPTERS` | `True` | app/canvas/config.py |
| `AGCORE_CANVAS_MAX_REVISIONS` | `100` | app/canvas/config.py |
| `AGCORE_CANVAS_MAX_CONTENT_BYTES` | `512 * 1024` | app/canvas/config.py |
| `AGCORE_CANVAS_RETENTION_MIN_REVISIONS` | `20` | app/canvas/config.py |
| `AGCORE_CANVAS_MAX_TITLE_CHARS` | `200` | app/canvas/config.py |
| `AGCORE_CANVAS_MAX_LIST_LIMIT` | `100` | app/canvas/config.py |
| `AGCORE_CANVAS_DEFAULT_PAGE_LIMIT` | `25` | app/canvas/config.py |
| `AGCORE_CANVAS_MAX_DIFF_LINES` | `2000` | app/canvas/config.py |
| `AGCORE_CANVAS_CONTEXT_TOKENS` | `3000` | app/canvas/config.py |
| `AGCORE_CANVAS_MAX_LIST_SCAN` | `1000` | app/canvas/config.py |
| `AGCORE_MCP_PROTECTED_PATHS` | `` | app/workflow/isolation.py |
| `AGCORE_MCP_STDIO_ALLOW_UNSANDBOXED` | `` | app/workflow/isolation.py |
| `AGCORE_R3_LLM_PLANNER` | `` | app/workflow/planner.py |
| `AGCORE_R3_CHECKPOINT_DB` | `` | app/workflow/checkpoint.py |
| `AGCORE_R3_LEDGER_DB` | `` | app/workflow/ledger.py |
| `AGCORE_R3_OFFICE_ADAPTER` | `` | app/api/workflow.py |
| `AGCORE_AGTOOLS_BASE_URL` | `` | app/api/workflow.py |
| `AGCORE_BETA_GATEWAY_TOKEN_FILE` | `` | app/gateway/client.py |

## AGPilot0006 (29 variables)

| 변수 | 기본값 | 위치 |
|---|---|---|
| `APP_ENV` | `development` | app/config.py |
| `HD2_DATA_DIR` | `str(BASE_DIR / "data"` | app/config.py |
| `DOCUMENT_SERVICE_TOKEN` | `` | app/config.py |
| `AUTH_REQUIRED` | `true` | app/config.py |
| `BYPASS_AUTH_IN_DEV` | `false` | app/config.py |
| `PARSING_TIMEOUT_SECONDS` | `300` | app/config.py |
| `MAX_CONCURRENT_JOBS` | `4` | app/config.py |
| `LIBREOFFICE_PATH` | `None` | app/config.py |
| `KNOWLEDGE_ENABLED` | `true` | app/config.py |
| `HD2_KNOWLEDGE_DIR` | `str(DATA_DIR / "knowledge"` | app/config.py |
| `KNOWLEDGE_MAX_READ_CHARS` | `400000` | app/config.py |
| `KNOWLEDGE_MAX_ROWS` | `5000` | app/config.py |
| `KNOWLEDGE_MAX_CELLS` | `50000` | app/config.py |
| `KNOWLEDGE_MAX_REVISIONS` | `20` | app/config.py |
| `KNOWLEDGE_VISION_CAPABILITY_FILE` | `None` | app/config.py |
| `KNOWLEDGE_VISION_GATEWAY_URL` | `os.getenv("AGTOOLS_GATEWAY_URL", ""` | app/config.py |
| `KNOWLEDGE_VISION_GATEWAY_ROUTE` | `` | app/config.py |
| `KNOWLEDGE_VISION_GATEWAY_TOKEN` | `` | app/config.py |
| `KNOWLEDGE_VISION_TIMEOUT_SECONDS` | `60` | app/config.py |
| `KNOWLEDGE_OCR_ENABLED` | `false` | app/config.py |
| `AGTOOLS_EMBEDDING_URL` | `` | app/services/vector_index.py |
| `AGTOOLS_EMBEDDING_MODEL` | `text-embedding-3-small` | app/services/vector_index.py |
| `AGTOOLS_EMBEDDING_API_KEY` | `` | app/services/vector_index.py |
| `AGTOOLS_EMBEDDING_OLLAMA_NUM_GPU` | `` | app/services/vector_index.py |
| `AGTOOLS_SEARXNG_URL` | `` | app/services/web_search.py |
| `AGTOOLS_EMBEDDING_REVISION` | `` | app/services/semantic_index.py |
| `AGTOOLS_INDEX_DAY_BATCH_UNITS` | `550` | app/services/semantic_index.py |
| `AGTOOLS_INDEX_QUIET_FROM` | `1` | app/services/semantic_index.py |
| `AGTOOLS_INDEX_QUIET_UNTIL` | `6` | app/services/semantic_index.py |
