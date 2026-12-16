"""Document Service Adapter Interface and Implementations.

Adheres to Single Responsibility Principle (SRP):
- Tier 1 (AGPilot0006): Pure Document Intelligence (Parsing, Hierarchy, Chunking, Search, Asset rendering).
- Tier 2 (AGCore Adapter): Protocol translation, token budget protection, and mock resilience fallback.
"""
import logging
from contextvars import ContextVar
from typing import Any, Dict, List, Optional
import httpx
from pydantic import BaseModel
from app.config import settings

logger = logging.getLogger("agcore.adapters.document")
document_owner_id: ContextVar[str] = ContextVar("document_owner_id", default="default_user")
tool_token_budget: ContextVar[Optional[int]] = ContextVar("tool_token_budget", default=None)

class DocumentSection(BaseModel):
    section_id: str
    title: str
    level: int
    content: str
    subsections: List[str] = []

class DocumentAdapter:
    """Interface for querying document intelligence services."""
    async def document_status(self, doc_id: str) -> Dict[str, Any]:
        """Canonical error fields for a document that could not be opened."""
        return {"code": "file_not_found"}

    async def get_outline(self, doc_id: str) -> Dict[str, Any]:
        raise NotImplementedError

    async def read_section(self, doc_id: str, section_id: str) -> Dict[str, Any]:
        raise NotImplementedError

    async def search(self, doc_id: str, query: str, limit: int = 5) -> Dict[str, Any]:
        raise NotImplementedError

    async def read_chunk(self, doc_id: str, chunk_id: str) -> Dict[str, Any]:
        raise NotImplementedError

    async def list_chunks(self, doc_id: str, cursor: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        raise NotImplementedError

    async def get_figure_info(self, doc_id: str, figure_id: str) -> Dict[str, Any]:
        raise NotImplementedError


class MockDocumentAdapter(DocumentAdapter):
    """In-memory Mock implementation for MVP, local testing, and offline fallback."""
    def __init__(self):
        self._docs = {
            "hd2lab-guide": {
                "title": "HD2Lab Platform Architecture Guide",
                "outline": [
                    {"section_id": "sec-1", "title": "1. Overview & Vision", "level": 1, "page": 1},
                    {"section_id": "sec-2", "title": "2. AI Gateway Architecture", "level": 1, "page": 3},
                    {"section_id": "sec-2-1", "title": "2.1 Routing and Policies", "level": 2, "page": 4},
                    {"section_id": "sec-3", "title": "3. Agent Core Platform", "level": 1, "page": 7},
                ],
                "sections": {
                    "sec-1": {
                        "title": "1. Overview & Vision",
                        "content": "HD2Lab은 다양한 생성형 AI 애플리케이션(HD2AI, Lingo, Universe 등)을 통합 서비스하는 차세대 플랫폼입니다.",
                        "chunk_ids": ["chk-1-1"],
                        "figure_ids": ["fig-hd2lab-logo"],
                    },
                    "sec-2": {
                        "title": "2. AI Gateway Architecture",
                        "content": "AI Gateway는 모든 AI 모델 호출의 단일 진입점으로서 인증, Rate Limiting, Persona 주입 및 토큰 예산을 관리합니다.",
                        "chunk_ids": ["chk-2-1"],
                        "figure_ids": ["fig-arch-overview"],
                    },
                    "sec-2-1": {
                        "title": "2.1 Routing and Policies",
                        "content": "AI Gateway v3는 5개의 전용 라우트(hd2ai-admin, hd2ai-public, lingo-admin, lingo-public, universe)를 독립적으로 제어합니다.",
                        "chunk_ids": ["chk-2-1-1"],
                        "figure_ids": [],
                    },
                    "sec-3": {
                        "title": "3. Agent Core Platform",
                        "content": "AGCore(AGPilot0005)는 LangGraph 기반 독립 에이전트 런타임으로서 도구 선택, 다단계 실행 루프, 컨텍스트 예산 관리를 담당합니다.",
                        "chunk_ids": ["chk-3-1"],
                        "figure_ids": ["fig-agent-loop"],
                    },
                },
                "chunks": {
                    "chk-1-1": {
                        "chunk_id": "chk-1-1",
                        "parent_section_id": "sec-1",
                        "content": "HD2Lab은 다양한 생성형 AI 애플리케이션(HD2AI, Lingo, Universe 등)을 통합 서비스하는 차세대 플랫폼입니다.",
                        "token_count": 42,
                        "source": {"type": "docx", "page": 1},
                    },
                    "chk-2-1": {
                        "chunk_id": "chk-2-1",
                        "parent_section_id": "sec-2",
                        "content": "AI Gateway는 모든 AI 모델 호출의 단일 진입점으로서 인증, Rate Limiting, Persona 주입 및 토큰 예산을 관리합니다.",
                        "token_count": 55,
                        "source": {"type": "docx", "page": 3},
                    },
                    "chk-2-1-1": {
                        "chunk_id": "chk-2-1-1",
                        "parent_section_id": "sec-2-1",
                        "content": "AI Gateway v3는 Routing 및 정책을 기반으로 5개의 전용 라우트(hd2ai-admin, hd2ai-public, lingo-admin, lingo-public, universe)를 독립적으로 제어합니다.",
                        "token_count": 52,
                        "source": {"type": "docx", "page": 4},
                    },
                    "chk-3-1": {
                        "chunk_id": "chk-3-1",
                        "parent_section_id": "sec-3",
                        "content": "AGCore(AGPilot0005)는 LangGraph 기반 독립 에이전트 런타임으로서 도구 선택, 다단계 실행 루프, 컨텍스트 예산 관리를 담당합니다.",
                        "token_count": 58,
                        "source": {"type": "docx", "page": 7},
                    },
                },
                "figures": {
                    "fig-hd2lab-logo": {
                        "figure_id": "fig-hd2lab-logo",
                        "document_id": "hd2lab-guide",
                        "caption": "HD2Lab Geometric Skew Mark Brand Logo",
                        "page_or_slide": 1,
                        "source_type": "embedded_image",
                        "asset_url": "/api/v1/documents/hd2lab-guide/figures/fig-hd2lab-logo/asset",
                    },
                    "fig-arch-overview": {
                        "figure_id": "fig-arch-overview",
                        "document_id": "hd2lab-guide",
                        "caption": "AI Gateway Topology and Route Architecture",
                        "page_or_slide": 3,
                        "source_type": "slide_render",
                        "asset_url": "/api/v1/documents/hd2lab-guide/figures/fig-arch-overview/asset",
                    },
                    "fig-agent-loop": {
                        "figure_id": "fig-agent-loop",
                        "document_id": "hd2lab-guide",
                        "caption": "LangGraph Agent Execution Loop Diagram",
                        "page_or_slide": 7,
                        "source_type": "chart",
                        "asset_url": "/api/v1/documents/hd2lab-guide/figures/fig-agent-loop/asset",
                    },
                },
            }
        }

    async def get_outline(self, doc_id: str) -> Dict[str, Any]:
        if doc_id not in self._docs:
            return {"error": True, "message": f"Document '{doc_id}' not found."}
        doc = self._docs[doc_id]
        return {
            "doc_id": doc_id,
            "title": doc["title"],
            "outline": doc["outline"],
        }

    async def read_section(self, doc_id: str, section_id: str) -> Dict[str, Any]:
        if doc_id not in self._docs:
            return {"error": True, "message": f"Document '{doc_id}' not found."}
        doc = self._docs[doc_id]
        if section_id not in doc["sections"]:
            return {"error": True, "message": f"Section '{section_id}' not found in document '{doc_id}'."}
        sec = doc["sections"][section_id]
        return {
            "doc_id": doc_id,
            "section_id": section_id,
            "title": sec.get("title", ""),
            "content": sec["content"],
            "chunk_ids": sec.get("chunk_ids", []),
            "figure_ids": sec.get("figure_ids", []),
        }

    async def search(self, doc_id: str, query: str, limit: int = 5) -> Dict[str, Any]:
        if doc_id not in self._docs:
            return {"error": True, "message": f"Document '{doc_id}' not found."}
        doc = self._docs[doc_id]
        matches = []
        q_lower = query.lower()
        for chunk in doc.get("chunks", {}).values():
            if q_lower in chunk["content"].lower():
                matches.append({
                    "chunk_id": chunk["chunk_id"],
                    "section_id": chunk["parent_section_id"],
                    "snippet": chunk["content"],
                    "score": 1.0,
                    "source": chunk["source"],
                })
                if len(matches) >= limit:
                    break
        return {
            "doc_id": doc_id,
            "query": query,
            "total_matches": len(matches),
            "results": matches,
        }

    async def read_chunk(self, doc_id: str, chunk_id: str) -> Dict[str, Any]:
        if doc_id not in self._docs:
            return {"error": True, "message": f"Document '{doc_id}' not found."}
        doc = self._docs[doc_id]
        if chunk_id not in doc.get("chunks", {}):
            return {"error": True, "message": f"Chunk '{chunk_id}' not found in document '{doc_id}'."}
        return {
            "doc_id": doc_id,
            **doc["chunks"][chunk_id]
        }

    async def list_chunks(self, doc_id: str, cursor: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        import hashlib
        if doc_id not in self._docs:
            return {"error": True, "code": "not_found"}
        chunks = list(self._docs[doc_id]["chunks"].values())
        snapshot = hashlib.sha256(doc_id.encode()).hexdigest()
        offset = int(cursor.split(":", 1)[1]) if cursor else 0
        if cursor and not cursor.startswith(snapshot + ":"):
            return {"error": True, "code": "snapshot_changed"}
        items = [{"chunk_id": c["chunk_id"], "section_id": c.get("parent_section_id"),
                  "source": c["source"], "token_count": c["token_count"],
                  "content_hash": hashlib.sha256(c["content"].encode()).hexdigest()}
                 for c in chunks]
        end = min(offset + limit, len(items))
        return {"document_id": doc_id, "snapshot_id": snapshot, "total_chunks": len(items),
                "chunks": items[offset:end], "next_cursor": f"{snapshot}:{end}" if end < len(items) else None}

    async def get_figure_info(self, doc_id: str, figure_id: str) -> Dict[str, Any]:
        if doc_id not in self._docs:
            return {"error": True, "message": f"Document '{doc_id}' not found."}
        doc = self._docs[doc_id]
        if figure_id not in doc.get("figures", {}):
            return {"error": True, "message": f"Figure '{figure_id}' not found in document '{doc_id}'."}
        return {
            "doc_id": doc_id,
            **doc["figures"][figure_id]
        }


def _require_readable_attachment(doc_id: str) -> None:
    """Revocation choke point for every agent read of a session attachment (Contract Lock §3.3).

    A detached or deleted attachment is refused here even if a stale ID reaches a tool call.
    An ID without a registry row is a pre-registry upload; its AGTools tenant still confines it.
    """
    from app.core.attachment_registry import registry
    from app.core.auth import current_execution_scope, current_run_conversation_id

    scope = current_execution_scope.get()
    conversation_id = current_run_conversation_id.get()
    if scope is None or not conversation_id:
        raise ValueError("attachment_scope_required")
    registry().require_readable(scope, conversation_id, doc_id)


def attachment_tool_target(doc_id: str) -> tuple[str, Dict[str, str]]:
    """WO-B01-S02 U2.3: the adapter's rules for a manifest ``document.*`` tool call on an attachment.

    Autonomous runs execute ``document.*`` through the AGTools manifest invoker, not through this
    adapter's methods. That invoker asks here for the upstream id and headers, so every such call
    passes the same registry guard (§3.3) and uses the same conversation attachment tenant.
    """
    from app.core.session_attachments import raw_attachment_id

    _require_readable_attachment(doc_id)
    return raw_attachment_id(doc_id), AGToolsHttpAdapter()._headers(attachment=True)


class AGToolsHttpAdapter(DocumentAdapter):
    """Direct HTTP REST client adapter connecting to AGPilot0006 Document Intelligence Service."""
    def __init__(self, base_url: Optional[str] = None, token: Optional[str] = None, timeout: Optional[float] = None):
        self.base_url = (base_url or settings.AGTOOLS_URL).rstrip("/")
        self.token = token or settings.AGTOOLS_TOKEN
        self.timeout = timeout or settings.AGTOOLS_TIMEOUT_SECONDS

    def _headers(self, *, attachment: bool = False) -> Dict[str, str]:
        from app.core.auth import current_execution_scope, current_run_conversation_id, is_agtools_token_valid
        from app.core.session_attachments import attachment_tenant

        if not settings.AGTOOLS_ENABLED:
            raise RuntimeError("agtools_disabled")
        if not is_agtools_token_valid(self.token):
            raise RuntimeError("agtools_token_missing_or_invalid")
        scope = current_execution_scope.get()
        resolved_owner = scope.owner_id if scope is not None else document_owner_id.get()
        resolved_tenant = scope.tenant_id if scope is not None else settings.AGTOOLS_TENANT
        if attachment:
            if scope is None:
                raise ValueError("attachment_scope_required")
            resolved_tenant = attachment_tenant(scope, current_run_conversation_id.get())
        headers = {
            "Accept": "application/json",
            "User-Agent": "HD2Lab-AGCore/1.1",
            "Authorization": f"Bearer {self.token.strip()}",
            "X-Owner-Id": resolved_owner,
            "X-Tenant-Id": resolved_tenant,
        }
        if attachment:
            headers["X-Access-Scope"] = "private"
        return headers

    def _document_target(self, doc_id: str, suffix: str) -> tuple[str, dict[str, str]]:
        from app.core.session_attachments import is_session_attachment, raw_attachment_id

        attachment = is_session_attachment(doc_id)
        upstream_id = raw_attachment_id(doc_id) if attachment else doc_id
        if attachment:
            _require_readable_attachment(doc_id)
        path = f"{self.base_url}/documents/{upstream_id}" + (f"/{suffix}" if suffix else "")
        return path, self._headers(attachment=attachment)

    async def delete_attachment(self, document_id: str) -> httpx.Response:
        """Physical delete in AGTools (WO-B01-S02 FIX-01). Only AGCore's attachment API calls this,
        after it revoked the attachment, so the read guard is bypassed on purpose."""
        from app.core.session_attachments import is_session_attachment, raw_attachment_id

        if not is_session_attachment(document_id):
            raise ValueError("invalid_attachment_reference")
        url = f"{self.base_url}/documents/{raw_attachment_id(document_id)}"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            return await client.delete(url, headers=self._headers(attachment=True))

    async def upload_attachment(self, filename: str, file: bytes, content_type: str) -> httpx.Response:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            return await client.post(
                f"{self.base_url}/documents", headers=self._headers(attachment=True),
                files={"file": (filename, file, content_type)},
            )

    async def read_attachment(self, document_id: str, view: str) -> httpx.Response:
        # The REST layer applies the registry guard itself (it must also serve status probes for
        # legacy adoption), so this path builds the target without it.
        from app.core.session_attachments import raw_attachment_id

        url = f"{self.base_url}/documents/{raw_attachment_id(document_id)}/{view}"
        headers = self._headers(attachment=True)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            return await client.get(url, headers=headers)

    async def document_status(self, doc_id: str) -> Dict[str, Any]:
        """Canonical error fields for a document that could not be opened (Contract Lock §7.3, §16.7)."""
        try:
            url, headers = self._document_target(doc_id, "status")
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.get(url, headers=headers)
        except httpx.TimeoutException:
            return {"code": "parser_failed", "reason": "parser_timeout", "retryable": True}
        except httpx.HTTPError:
            return {"code": "parser_failed", "reason": "parser_unavailable", "retryable": True}
        except (RuntimeError, ValueError):
            return {"code": "parser_failed", "reason": "parser_not_configured"}
        if resp.status_code == 404:
            return {"code": "file_not_found"}
        if resp.status_code == 429:
            return {"code": "parser_failed", "reason": "upstream_busy", "retryable": True}
        if resp.status_code >= 500:
            return {"code": "parser_failed", "reason": "parser_unavailable", "retryable": True,
                    "upstream_status": resp.status_code}
        if resp.status_code != 200:
            return {"code": "parser_failed", "reason": "upstream_rejected", "upstream_status": resp.status_code}
        body = resp.json() or {}
        status = str(body.get("status") or "")
        if status in ("queued", "processing"):
            return {"code": "index_not_ready", "retryable": True, "parse_status": status}
        if status == "failed":
            # §10: the input fault named by AGTools' error_message (never the message itself: it can hold paths)
            from app.workspace.ingest import parse_failure_reason

            return {"code": "parser_failed", "parse_status": status,
                    "reason": parse_failure_reason(str(body.get("error_message") or ""))}
        if status in ("deleting", "deleted"):
            return {"code": "file_not_found"}
        return {"code": "text_not_available", "parse_status": status}

    async def get_outline(self, doc_id: str) -> Dict[str, Any]:
        url, headers = self._document_target(doc_id, "outline")
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                return {
                    "doc_id": doc_id,
                    "document_name": data.get('document_name') or data.get('filename') or '첨부 문서',
                    "status": data.get("status"),
                    "outline": data.get("sections", []),
                }
            if resp.status_code == 404:
                return {"error": True, "code": "not_found", "message": f"Document '{doc_id}' not found in AGTools."}
            return {"error": True, "code": f"http_{resp.status_code}", "message": resp.text}

    async def read_section(self, doc_id: str, section_id: str) -> Dict[str, Any]:
        url, headers = self._document_target(doc_id, f"sections/{section_id}")
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                content = data.get("content") or ""
                budget = tool_token_budget.get()
                truncated = False
                if budget is not None and budget > 0:
                    char_cap = max(256, int(budget * 3))
                    if len(content) > char_cap:
                        content = content[:char_cap] + "\n...[토큰 예산에 맞춰 섹션 일부 생략됨]"
                        truncated = True
                out = {
                    "doc_id": doc_id,
                    "section_id": data.get("section_id"),
                    "title": data.get("title"),
                    "content": content,
                    "figure_ids": data.get("figure_ids", []),
                    "source": data.get("source"),
                }
                if truncated:
                    out["truncated"] = True
                return out
            if resp.status_code == 404:
                return {"error": True, "code": "not_found", "message": f"Section '{section_id}' not found in document '{doc_id}'."}
            return {"error": True, "code": f"http_{resp.status_code}", "message": resp.text}

    async def search(self, doc_id: str, query: str, limit: int = 5) -> Dict[str, Any]:
        url, headers = self._document_target(doc_id, "search")
        payload: Dict[str, Any] = {"query": query, "limit": limit}
        budget = tool_token_budget.get()
        if budget is not None and budget > 0:
            payload["token_budget"] = int(budget)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                return {
                    "doc_id": doc_id,
                    "query": query,
                    "total_matches": data.get("total_matches", 0),
                    "results": data.get("results", []),
                }
            if resp.status_code == 404:
                return {"error": True, "code": "not_found", "message": f"Document '{doc_id}' not found in AGTools."}
            return {"error": True, "code": f"http_{resp.status_code}", "message": resp.text}

    async def read_chunk(self, doc_id: str, chunk_id: str) -> Dict[str, Any]:
        url, headers = self._document_target(doc_id, f"chunks/{chunk_id}")
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                return {
                    "doc_id": doc_id,
                    "chunk_id": data.get("chunk_id"),
                    "parent_section_id": data.get("parent_section_id"),
                    "content": data.get("content"),
                    "token_count": data.get("token_count", 0),
                    "figure_ids": data.get("figure_ids", []),
                    "source": data.get("source"),
                }
            if resp.status_code == 404:
                return {"error": True, "code": "not_found", "message": f"Chunk '{chunk_id}' not found in document '{doc_id}'."}
            return {"error": True, "code": f"http_{resp.status_code}", "message": resp.text}

    async def list_chunks(self, doc_id: str, cursor: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        url, headers = self._document_target(doc_id, "chunks")
        params = {"limit": limit}
        if cursor:
            params["cursor"] = cursor
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(url, params=params, headers=headers)
            if resp.status_code == 200:
                return resp.json()
            return {"error": True, "code": f"http_{resp.status_code}"}

    async def get_figure_info(self, doc_id: str, figure_id: str) -> Dict[str, Any]:
        url, headers = self._document_target(doc_id, f"figures/{figure_id}")
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                asset_id = data.get("asset_id")
                return {
                    "doc_id": doc_id,
                    "figure_id": data.get("figure_id"),
                    "caption": data.get("caption"),
                    "page_or_slide": data.get("page_or_slide"),
                    "source_type": data.get("source_type"),
                    "visual_description": data.get("visual_description"),
                    "asset_url": f"{self.base_url}/documents/{doc_id}/figures/{figure_id}/asset",
                }
            if resp.status_code == 404:
                return {"error": True, "code": "not_found", "message": f"Figure '{figure_id}' not found in document '{doc_id}'."}
            return {"error": True, "code": f"http_{resp.status_code}", "message": resp.text}


# Primary document adapter used across AGCore (fail-closed HTTP only; no mock fallback)
document_adapter: DocumentAdapter = AGToolsHttpAdapter()


# --------------------------------------------------------------------------- CLOSE-02 U02-e
# Every model-facing document method answers with a canonical error instead of letting a raw exception or
# an upstream body escape: AGTools off / token missing, timeouts, connection errors and HTTP statuses.
_DOCUMENT_METHODS = ("get_outline", "read_section", "search", "read_chunk", "list_chunks",
                     "get_figure_info")


def document_error(code: str, reason: str, *, retryable: bool, status: Optional[int] = None) -> Dict[str, Any]:
    context: Dict[str, Any] = {"reason": reason}
    if status is not None:
        context["http_status"] = status
    return {"error": True, "code": code, "retryable": retryable, "message": reason, "context": context}


def _canonical_http(result: Any) -> Any:
    if not (isinstance(result, dict) and result.get("error") is True):
        return result
    code = str(result.get("code") or "")
    if not code.startswith("http_"):
        return result
    try:
        status = int(code[5:])
    except ValueError:
        return document_error("upstream_error", "agtools_http_error", retryable=False)
    if status == 404:
        return document_error("file_not_found", "document_not_found", retryable=False, status=status)
    if status == 409:
        return document_error("index_not_ready", "document_parsing", retryable=True, status=status)
    if status == 429:
        return document_error("rate_limited", "agtools_rate_limited", retryable=True, status=status)
    if status in (401, 403):
        return document_error("access_denied", "agtools_refused", retryable=False, status=status)
    if status >= 500:
        return document_error("transient_backend", "agtools_server_error", retryable=True, status=status)
    return document_error("invalid_request", "agtools_rejected_request", retryable=False, status=status)


# captured at import: a test may replace this module's ``httpx`` name with a stub
_HTTPX_TIMEOUT = httpx.TimeoutException
_HTTPX_ERROR = httpx.HTTPError


def _guarded_document_method(fn):
    import functools

    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        try:
            return _canonical_http(await fn(self, *args, **kwargs))
        except _HTTPX_TIMEOUT:
            return document_error("transient_backend", "agtools_timeout", retryable=True)
        except _HTTPX_ERROR:
            return document_error("transient_backend", "agtools_unreachable", retryable=True)
        except RuntimeError as exc:
            if str(exc) == "agtools_disabled":
                return document_error("service_unavailable", "agtools_disabled", retryable=False)
            if str(exc) == "agtools_token_missing_or_invalid":
                return document_error("service_unavailable", "agtools_auth_unavailable", retryable=False)
            raise
        except ValueError as exc:
            if str(exc) == "attachment_scope_required":
                return document_error("access_denied", "attachment_scope_required", retryable=False)
            raise

    return wrapper


for _name in _DOCUMENT_METHODS:
    setattr(AGToolsHttpAdapter, _name, _guarded_document_method(getattr(AGToolsHttpAdapter, _name)))
