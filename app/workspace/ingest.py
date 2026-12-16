"""Document ingestion: reuse the AGTools (AGPilot0006) parser over HTTP, extract plain text locally.

No PDF/DOCX/PPTX parser is implemented here. Structured formats go to the existing AGTools
Document API; text-like files are decoded locally and chunked by `chunking.py`.
"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol

import httpx

from app.workspace.chunking import CHUNKING_VERSION, SourceChunk, chunk_text
from app.workspace.config import WorkspaceSettings

STRUCTURED_EXTENSIONS = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    # WO-R3.1 WO-01: AGTools already parses these (sheet chunks; images through its vision engine).
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".xml", ".html", ".htm",
    ".log", ".ini", ".cfg", ".toml", ".rst", ".tex", ".py", ".ts", ".tsx", ".js", ".jsx", ".css", ".sql", ".sh",
    # WO-PRERELEASE-01 WP-06: source code is read as raw text (direct read + keyword search).
    ".mjs", ".cjs", ".vue", ".svelte", ".scss", ".sass", ".less", ".java", ".kt", ".kts", ".scala", ".go", ".rs",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".m", ".mm", ".swift", ".cs", ".fs", ".vb", ".rb", ".php",
    ".pl", ".pm", ".lua", ".r", ".jl", ".dart", ".ex", ".exs", ".erl", ".hs", ".clj", ".groovy", ".gradle",
    ".bash", ".zsh", ".fish", ".ps1", ".bat", ".cmd", ".mk", ".cmake", ".proto", ".graphql", ".gql", ".tf",
    ".hcl", ".conf", ".properties", ".env", ".lock", ".pyi", ".ipynb", ".svg", ".diff", ".patch", ".srt", ".vtt",
}
# Text files known by name (no extension, or a dotfile).
TEXT_FILENAMES = {
    "dockerfile", "containerfile", "makefile", "gnumakefile", "procfile", "gemfile", "rakefile", "vagrantfile",
    "jenkinsfile", "license", "licence", "copying", "notice", "authors", "contributors", "changelog", "readme",
    "codeowners", ".gitignore", ".gitattributes", ".gitmodules", ".dockerignore", ".editorconfig", ".npmrc",
    ".nvmrc", ".prettierrc", ".eslintrc", ".babelrc", ".flake8", ".pylintrc", ".python-version", ".env.example",
}
# "config.yaml.example", "settings.py.sample": judged by the name under the suffix.
_BINARY_EXTENSIONS = {
    ".pdf", ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".zip",
    ".gz", ".tgz", ".bz2", ".xz", ".7z", ".jar", ".so", ".dll", ".exe", ".bin", ".sqlite", ".sqlite3", ".db",
}
TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".tmpl", ".dist", ".orig", ".bak")
TEXT_MIME_PREFIXES = ("text/",)
TEXT_MIME_EXACT = {"application/json", "application/xml", "application/x-yaml", "application/csv"}


class ExtractionError(Exception):
    """Document extraction failure carrying a stable code.

    WO-B01-S02 U2.5 (§10, §16.7): parser outcomes use the canonical codes with ``reason`` and
    ``retryable``; an input fault is never retryable, a transport fault always is.
    """

    def __init__(self, code: str, detail: str = "", *, reason: Optional[str] = None,
                 retryable: Optional[bool] = None, upstream_status: Optional[int] = None) -> None:
        self.code = code
        self.detail = detail[:500]
        self.reason = reason
        self.retryable = retryable
        self.upstream_status = upstream_status
        super().__init__(code)


class ParserUnavailable(ExtractionError):
    def __init__(self, detail: str = "parser service unreachable", *, reason: str = "parser_unavailable") -> None:
        super().__init__("parser_failed", detail, reason=reason, retryable=True)


#: AGTools job ``error_message`` → input-fault reason (§10). Matched case-insensitively.
_FAILURE_REASONS = (
    ("encrypted", ("encrypt", "password")),
    ("damaged", ("damaged", "corrupt", "xref", "broken", "cannot open", "failed to open", "syntax error", "eof")),
    ("no_text_layer", ("no text layer", "no_text_layer", "no extractable text", "scanned")),
)


def parse_failure_reason(message: str) -> str:
    lowered = (message or "").lower()
    for reason, needles in _FAILURE_REASONS:
        if any(needle in lowered for needle in needles):
            return reason
    return "upstream_failed"


def upload_refusal(response: "httpx.Response") -> ExtractionError:
    """An AGTools upload refusal by status (§10 / §16.7)."""
    status = response.status_code
    try:
        detail = str(response.json().get("detail") or "")
    except (ValueError, AttributeError):
        detail = ""
    head = detail.split(":", 1)[0].strip()
    if status == 413:
        return ExtractionError("file_too_large", detail or f"HTTP {status}", retryable=False, upstream_status=status)
    if status == 415:
        return ExtractionError("unsupported_media_type", detail or f"HTTP {status}", retryable=False,
                               reason=head if head == "binary_content" else "upstream_rejected", upstream_status=status)
    if status == 422 and head == "decode_failed":
        return ExtractionError("text_not_available", detail, reason="decode_failed", retryable=False, upstream_status=status)
    if status in (400, 422):
        return ExtractionError("invalid_request", detail or f"HTTP {status}", reason="upstream_rejected",
                               retryable=False, upstream_status=status)
    if status == 429:
        return ExtractionError("parser_failed", f"HTTP {status}", reason="upstream_busy", retryable=True, upstream_status=status)
    return ExtractionError("parser_failed", f"HTTP {status}", reason="parser_unavailable", retryable=True,
                           upstream_status=status)


@dataclass
class ExtractionResult:
    chunks: List[SourceChunk]
    parser_version: str
    chunking_version: str
    extraction_source: str
    metadata: Dict[str, Any] = field(default_factory=dict)


class DocumentIngestor(Protocol):
    def supports(self, name: str, mime_type: Optional[str]) -> bool: ...

    def extract(self, name: str, mime_type: Optional[str], data: bytes) -> ExtractionResult: ...


def _extension(name: str) -> str:
    return os.path.splitext(name or "")[1].lower()


def _is_textual(name: str, mime_type: Optional[str]) -> bool:
    lower = os.path.basename(name or "").lower()
    if lower in TEXT_FILENAMES:
        return True
    for suffix in TEMPLATE_SUFFIXES:
        if lower.endswith(suffix) and len(lower) > len(suffix):
            inner = lower[: -len(suffix)]
            return _is_textual(inner, None) or _extension(inner) not in _BINARY_EXTENSIONS
    extension = _extension(name)
    if extension in TEXT_EXTENSIONS:
        return True
    mime = (mime_type or "").lower()
    if any(mime.startswith(prefix) for prefix in TEXT_MIME_PREFIXES):
        return True
    return mime in TEXT_MIME_EXACT


class LocalTextIngestor:
    """Local extraction for text-like files (no structured-document parsing)."""

    parser_version = "local-text-v1"

    def __init__(self, settings: WorkspaceSettings) -> None:
        self.settings = settings

    def supports(self, name: str, mime_type: Optional[str]) -> bool:
        return _is_textual(name, mime_type)

    def extract(self, name: str, mime_type: Optional[str], data: bytes) -> ExtractionResult:
        from app.workspace.textutil import decode_text  # U2.6 PRE-GATE FIX-03

        text = decode_text(data)[0] or data.decode("utf-8", errors="replace")
        if text.startswith("\ufeff"):
            text = text.lstrip("\ufeff")
        chunks = chunk_text(
            text,
            target_tokens=self.settings.chunk_target_tokens,
            overlap_tokens=self.settings.chunk_overlap_tokens,
            max_tokens=self.settings.chunk_max_tokens,
            page_number=None,
            section=None,
        )
        if not chunks:
            raise ExtractionError("empty_document", "no text content")
        return ExtractionResult(
            chunks=chunks,
            parser_version=self.parser_version,
            chunking_version=CHUNKING_VERSION,
            extraction_source="local_text",
        )


class AGToolsIngestor:
    """Reuses the AGTools document parser and chunking results (AGPilot0006)."""

    def __init__(
        self,
        settings: WorkspaceSettings,
        *,
        tenant_id: str = "",
        owner_id: str = "",
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.settings = settings
        self.tenant_id = tenant_id
        self.owner_id = owner_id
        self._client = client

    # -- helpers -----------------------------------------------------------------
    def supports(self, name: str, mime_type: Optional[str]) -> bool:
        if not self.settings.agtools_enabled:
            return False
        return _extension(name) in STRUCTURED_EXTENSIONS

    def _headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {"X-Access-Scope": "read_write"}
        if self.settings.agtools_token:
            headers["X-Service-Token"] = self.settings.agtools_token
        if self.owner_id:
            headers["X-Owner-Id"] = self.owner_id
        if self.tenant_id:
            headers["X-Tenant-Id"] = self.tenant_id
        return headers

    def _client_or_new(self) -> tuple[httpx.Client, bool]:
        if self._client is not None:
            return self._client, False
        return (
            httpx.Client(
                base_url=self.settings.agtools_url.rstrip("/"),
                timeout=self.settings.agtools_timeout_seconds,
                trust_env=False,
            ),
            True,
        )

    def _wait_for_parse(self, client: httpx.Client, document_id: str) -> Dict[str, Any]:
        import time

        deadline = time.monotonic() + max(1.0, self.settings.parser_max_wait_seconds)
        while True:
            response = client.get(f"/documents/{document_id}/status", headers=self._headers())
            if response.status_code == 404:
                raise ExtractionError("parser_failed", "document disappeared during parsing",
                                      reason="upstream_missing", retryable=True, upstream_status=404)
            response.raise_for_status()
            status = response.json()
            state = (status.get("status") or "").lower()
            if state in {"completed", "ready"}:
                return status
            if state in {"failed", "error", "cancelled"}:
                message = str(status.get("error_message") or state)
                # only the exception type is kept: AGTools messages can carry server paths (§7)
                raise ExtractionError("parser_failed", message.split(":", 1)[0][:80],
                                      reason=parse_failure_reason(message), retryable=False)
            if time.monotonic() >= deadline:
                raise ExtractionError("parser_failed", "document parsing exceeded the wait budget",
                                      reason="parser_timeout", retryable=True)
            time.sleep(max(0.01, self.settings.parser_poll_interval_seconds))

    def _section_titles(self, client: httpx.Client, document_id: str) -> Dict[str, str]:
        try:
            response = client.get(
                f"/documents/{document_id}/outline", params={"limit": 500}, headers=self._headers()
            )
            if response.status_code != 200:
                return {}
            payload = response.json()
            return {
                str(section.get("section_id")): str(section.get("title") or "")
                for section in payload.get("sections") or []
                if section.get("section_id")
            }
        except Exception:
            return {}

    def _list_chunks(self, client: httpx.Client, document_id: str) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        while True:
            params: Dict[str, Any] = {"limit": 100, "include_content": "true"}
            if cursor:
                params["cursor"] = cursor
            response = client.get(f"/documents/{document_id}/chunks", params=params, headers=self._headers())
            response.raise_for_status()
            payload = response.json()
            items.extend(payload.get("chunks") or [])
            cursor = payload.get("next_cursor")
            if not cursor or len(items) >= self.settings.index_max_chunks_per_file:
                break
        return items[: self.settings.index_max_chunks_per_file]

    @staticmethod
    def _page_of(source: Dict[str, Any]) -> Optional[int]:
        if not isinstance(source, dict):
            return None
        for key in ("page", "slide", "slide_start"):
            value = source.get(key)
            if isinstance(value, int) and value > 0:
                return value
        return None

    def extract(self, name: str, mime_type: Optional[str], data: bytes) -> ExtractionResult:
        client, owned = self._client_or_new()
        try:
            files = {
                "file": (
                    name,
                    data,
                    mime_type or STRUCTURED_EXTENSIONS.get(_extension(name), "application/octet-stream"),
                )
            }
            try:
                # CLOSE-02 U03-c: parse only; AGCore embeds Workspace chunks itself (no double embedding)
                upload = client.post("/documents", files=files, headers=self._headers(),
                                     params={"semantic_index": "false"})
            except httpx.TimeoutException as exc:
                raise ParserUnavailable(str(exc), reason="parser_timeout") from exc
            except (httpx.ConnectError, httpx.ReadError) as exc:
                raise ParserUnavailable(str(exc)) from exc
            if upload.status_code not in (200, 201, 202):
                raise upload_refusal(upload)
            document_id = str(upload.json().get("document_id") or "")
            if not document_id:
                raise ExtractionError("parser_failed", "missing document_id", reason="upstream_contract", retryable=False)

            status = self._wait_for_parse(client, document_id)
            parser_version = str(status.get("parser_version") or "agtools")

            section_titles = self._section_titles(client, document_id)
            listed = self._list_chunks(client, document_id)
            if not listed:
                text_response = client.get(f"/documents/{document_id}/text", headers=self._headers())
                if text_response.status_code != 200:
                    raise ExtractionError("empty_document", "parser returned no chunks")
                text = str(text_response.json().get("text") or "")
                if not text.strip() and _extension(name) in IMAGE_EXTENSIONS:
                    # A valid image whose vision description is unavailable: nothing to index.
                    raise ExtractionError("no_extractable_text", "image has no text without a vision description")
                chunks = chunk_text(
                    text,
                    target_tokens=self.settings.chunk_target_tokens,
                    overlap_tokens=self.settings.chunk_overlap_tokens,
                    max_tokens=self.settings.chunk_max_tokens,
                )
                if not chunks:
                    if _extension(name) in IMAGE_EXTENSIONS:
                        raise ExtractionError("no_extractable_text", "image has no text without a vision description")
                    raise ExtractionError("empty_document", "parser returned empty text")
                return ExtractionResult(
                    chunks=chunks,
                    parser_version=parser_version,
                    chunking_version=CHUNKING_VERSION,
                    extraction_source="agtools_text",
                    metadata={"document_id": document_id},
                )

            # WP-08: use inline content returned by include_content=true when available;
            # fall back to per-chunk GET for older AGTools servers.
            def fetch(item: Dict[str, Any]) -> SourceChunk:
                chunk_id = str(item.get("chunk_id"))
                if isinstance(item.get("content"), str):
                    payload = item
                else:
                    detail = client.get(f"/documents/{document_id}/chunks/{chunk_id}", headers=self._headers())
                    detail.raise_for_status()
                    payload = detail.json()
                source = payload.get("source") or item.get("source") or {}
                section_id = str(payload.get("parent_section_id") or item.get("section_id") or "")
                content = str(payload.get("content") or "")
                return SourceChunk(
                    content=content,
                    token_count=int(payload.get("token_count") or 0),
                    page_number=self._page_of(source),
                    # XLSX chunks are located by sheet name (WO-R3.1 WO-01 citations).
                    section=(source.get("sheet") if isinstance(source, dict) else None)
                    or section_titles.get(section_id) or None,
                    offset_start=0,
                    offset_end=len(content),
                    metadata={"agtools_chunk_id": chunk_id, "section_id": section_id or None},
                )

            with ThreadPoolExecutor(max_workers=max(1, self.settings.parser_chunk_fetch_concurrency)) as pool:
                chunks = list(pool.map(fetch, listed))
            chunks = [chunk for chunk in chunks if chunk.content.strip()]
            if not chunks:
                if _extension(name) in IMAGE_EXTENSIONS:
                    raise ExtractionError("no_extractable_text", "image has no text without a vision description")
                raise ExtractionError("empty_document", "parser chunks were empty")
            return ExtractionResult(
                chunks=chunks,
                parser_version=parser_version,
                chunking_version="agtools",
                extraction_source="agtools",
                metadata={"document_id": document_id, "chunks_from_parser": True},
            )
        except (httpx.ConnectError, httpx.ReadError, httpx.TimeoutException, httpx.HTTPStatusError) as exc:
            if isinstance(exc, httpx.TimeoutException):
                raise ParserUnavailable(str(exc), reason="parser_timeout") from exc
            if isinstance(exc, (httpx.ConnectError, httpx.ReadError)):
                raise ParserUnavailable(str(exc)) from exc
            status = exc.response.status_code
            if status == 429 or status >= 500:
                raise upload_refusal(exc.response) from exc
            raise ExtractionError("parser_failed", str(exc), reason="upstream_failed", retryable=False,
                                  upstream_status=status) from exc
        finally:
            if owned:
                client.close()


class CompositeIngestor:
    """Dispatches to AGTools for structured documents and to local text extraction otherwise."""

    def __init__(self, settings: WorkspaceSettings, agtools: Optional[AGToolsIngestor] = None) -> None:
        self.settings = settings
        self.local = LocalTextIngestor(settings)
        self.agtools = agtools

    def for_scope(self, tenant_id: str, owner_id: str) -> "CompositeIngestor":
        """Return an ingestor bound to the caller scope (AGTools owner/tenant headers)."""

        agtools = None
        if self.settings.agtools_enabled:
            agtools = AGToolsIngestor(self.settings, tenant_id=tenant_id, owner_id=owner_id)
        return CompositeIngestor(self.settings, agtools)

    def supports(self, name: str, mime_type: Optional[str]) -> bool:
        return self.local.supports(name, mime_type) or bool(self.agtools and self.agtools.supports(name, mime_type))

    def extract(self, name: str, mime_type: Optional[str], data: bytes) -> ExtractionResult:
        if self.agtools is not None and self.agtools.supports(name, mime_type):
            try:
                return self.agtools.extract(name, mime_type, data)
            except ParserUnavailable:
                if self.local.supports(name, mime_type):
                    return self.local.extract(name, mime_type, data)
                raise
            except ExtractionError:
                raise
        if self.local.supports(name, mime_type):
            return self.local.extract(name, mime_type, data)
        raise ExtractionError("unsupported_media_type", f"no parser for {mime_type or _extension(name)}")
