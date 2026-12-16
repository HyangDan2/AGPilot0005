"""Model-agnostic embedding providers.

R21 FIX-01: three real paths plus the offline baseline.

* :class:`GatewayEmbeddingProvider` — the AI Gateway's ``POST /internal/{route}/embeddings``
  surface.  The model is **not** configured here: it is read from the Gateway capability
  snapshot (``GET /admin/ai-gateway/api/capabilities?format=knowledge`` exported to a file by
  ``capability_cli.py``), so no model name is hard-coded in AGCore.
* :class:`RemoteEmbeddingProvider` — OpenAI-compatible (``/v1/embeddings``) or Ollama
  (``/api/embed``) endpoint.
* :class:`LocalHashEmbeddingProvider` — offline signed feature hashing used when neither is
  configured.

Providers are never mixed: the vector index key is `{model_id}:{dimension}`, so a model or
dimension change starts a separate index instead of reusing incompatible vectors.
"""
from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

import httpx

from app.workspace.config import WorkspaceSettings

_HANGUL = r"\uac00-\ud7a3"
_TOKEN_RE = re.compile(rf"[0-9A-Za-z{_HANGUL}]+(?:[._-][0-9A-Za-z{_HANGUL}]+)*")
GATEWAY_EMBEDDING_ENDPOINT_VERIFIED = True
GATEWAY_MAX_BATCH = 64


@functools.lru_cache(maxsize=65536)
def _cached_feature_bucket(key: str, dimension: int) -> Tuple[int, float]:
    digest = hashlib.blake2b(key.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest[:4], "little") % dimension, (1.0 if (digest[4] & 1) == 0 else -1.0)


class EmbeddingUnavailable(RuntimeError):
    """The provider cannot serve requests right now (network, config or quota)."""


class EmbeddingProvider(Protocol):
    provider_name: str
    model_id: str
    dimension: int
    batch_size: int
    max_input_tokens: int
    timeout: float
    available: bool
    index_key: str

    def embed_documents(self, texts: Sequence[str]) -> List[List[float]]: ...

    def embed_query(self, text: str) -> List[float]: ...


def _l2(vector: List[float]) -> List[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0:
        return vector
    return [value / norm for value in vector]


class LocalHashEmbeddingProvider:
    """Offline, dependency-free multilingual signed feature hashing.

    Deterministic across processes and machines: word features plus character 2/3-grams (which
    capture Korean particles and technical stems). Quality is below a trained model but it needs
    no GPU, no network and no paid API, which is the preview baseline.
    """

    provider_name = "local"
    semantic = False  # WO-R34: lexical feature hashing, not a semantic model

    def __init__(self, settings: WorkspaceSettings) -> None:
        self.model_id = settings.embedding_model if settings.embedding_provider == "local" else "local-hash-v1"
        self.dimension = int(settings.embedding_dimension)
        self.batch_size = max(1, int(settings.embedding_batch_size))
        self.max_input_tokens = int(settings.embedding_max_input_tokens)
        self.timeout = float(settings.embedding_timeout_seconds)
        self.available = True
        self.index_key = f"{self.model_id}:{self.dimension}"

    def _embed_one(self, text: str) -> List[float]:
        vector = [0.0] * self.dimension
        cleaned = re.sub(r"\s+", " ", (text or "").casefold()).strip()
        if not cleaned:
            return vector
        dim = self.dimension
        for token in _TOKEN_RE.findall(cleaned):
            index, sign = _cached_feature_bucket(f"w:{token}", dim)
            vector[index] += sign * 2.0
            tlen = len(token)
            if tlen >= 2:
                for size in (2, 3):
                    if tlen < size:
                        continue
                    for start in range(tlen - size + 1):
                        gram_index, gram_sign = _cached_feature_bucket(f"g{size}:{token[start : start + size]}", dim)
                        vector[gram_index] += gram_sign
        return _l2(vector)

    def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        return [self._embed_one(text) for text in texts]

    def embed_query(self, text: str) -> List[float]:
        return self._embed_one(text)


class RemoteEmbeddingProvider:
    """OpenAI-compatible (`/v1/embeddings`) or Ollama (`/api/embed`) HTTP embedding provider."""

    provider_name = "remote"
    semantic = True

    def __init__(
        self,
        settings: WorkspaceSettings,
        *,
        client: Optional[httpx.Client] = None,
        probe: bool = False,
    ) -> None:
        self.url = (settings.embedding_url or "").strip()
        self.model_id = settings.embedding_remote_model
        self.dimension = int(settings.embedding_dimension)
        self.batch_size = max(1, int(settings.embedding_batch_size))
        self.max_input_tokens = int(settings.embedding_max_input_tokens)
        self.timeout = float(settings.embedding_timeout_seconds)
        self.api_key = settings.embedding_api_key
        self.index_key = f"{self.model_id}:{self.dimension}"
        self._client = client
        self._lock = threading.Lock()
        self._probed = False
        self._available = bool(self.url)
        if probe and self.url:
            self.available  # probe on construction when explicitly requested

    @property
    def available(self) -> bool:
        if not self.url:
            return False
        if self._probed:
            return self._available
        with self._lock:
            if not self._probed:
                try:
                    self.embed_documents(["ping"])
                    self._available = True
                except Exception:
                    self._available = False
                self._probed = True
        return self._available

    def _client_or_new(self) -> tuple[httpx.Client, bool]:
        if self._client is not None:
            return self._client, False
        return httpx.Client(timeout=self.timeout, trust_env=False), True

    def _embed_batch(self, client: httpx.Client, texts: Sequence[str]) -> List[List[float]]:
        payload: dict[str, Any] = {
            "model": self.model_id,
            "input": [text[: self.max_input_tokens * 4] for text in texts],
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        is_ollama = self.url.endswith("/api/embed")
        if is_ollama:
            payload.pop("input", None)
            payload["input"] = [text[: self.max_input_tokens * 4] for text in texts]
        response = client.post(self.url, json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
        if is_ollama:
            return [list(map(float, vector)) for vector in data.get("embeddings") or []]
        items = sorted(data.get("data") or [], key=lambda item: item.get("index", 0))
        return [list(map(float, item["embedding"])) for item in items]

    def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        if not self.url:
            raise EmbeddingUnavailable("embedding_url_not_configured")
        client, owned = self._client_or_new()
        vectors: List[List[float]] = []
        try:
            for start in range(0, len(texts), self.batch_size):
                batch = list(texts[start : start + self.batch_size])
                if not batch:
                    continue
                try:
                    vectors.extend(self._embed_batch(client, batch))
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    self._available = False
                    self._probed = True
                    raise EmbeddingUnavailable(str(exc)) from exc
        finally:
            if owned:
                client.close()
        if len(vectors) != len(texts):
            raise EmbeddingUnavailable("embedding_count_mismatch")
        if vectors:
            observed = len(vectors[0])
            if observed != self.dimension:
                # Dimension is a property of the model, not a per-request choice.
                self.dimension = observed
                self.index_key = f"{self.model_id}:{observed}"
        return [_l2(vector) for vector in vectors]

    def embed_query(self, text: str) -> List[float]:
        vectors = self.embed_documents([text])
        if not vectors:
            raise EmbeddingUnavailable("empty_embedding")
        return vectors[0]


def load_embedding_capability(path: Optional[str] = None) -> Dict[str, Any]:
    """Read the Gateway capability snapshot that names the embedding models.

    Accepts either the ``?format=knowledge`` payload (``embedding_models``) or the full
    snapshot (``models[]`` with an ``embedding`` capability).  The Gateway decides the
    model; AGCore only reads it.
    """
    candidate = path or os.environ.get("AGCORE_WORKSPACE_EMBEDDING_CAPABILITY_FILE") or ""
    if not candidate:
        return {}
    file_path = Path(candidate)
    try:
        return json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def select_embedding_model(capability: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """Pick the first embedding model the Gateway declares. Never a hard-coded name."""

    if not isinstance(capability, dict):
        return None, "capability_missing"
    declared = capability.get("embedding_models")
    if isinstance(declared, list) and declared:
        first = declared[0]
        if isinstance(first, dict):
            return str(first.get("id") or first.get("model") or ""), "gateway:embedding_models"
        if isinstance(first, str) and first:
            return first, "gateway:embedding_models"
    models = capability.get("models")
    if isinstance(models, list):
        for model in models:
            if not isinstance(model, dict):
                continue
            caps = [str(item).lower() for item in model.get("capabilities", [])]
            if "embedding" in caps or model.get("embedding") is True:
                return str(model.get("id") or model.get("name") or ""), "gateway:models"
    return None, "embedding_capability_absent"


_QUERY_CONTEXT = threading.local()


class GatewayEmbeddingProvider:
    """AI Gateway embedding path (``dk/v1`` FIX-01).

    ``available`` is a cheap configuration fact (endpoint + route token + capability model),
    not a network probe: a search must not pay a round trip to learn it is degraded.  A real
    call failure raises :class:`EmbeddingUnavailable`, which the retriever turns into an
    explicit keyword fallback (``embedding_failed``).
    """

    provider_name = "gateway"
    semantic = True

    def __init__(
        self,
        settings: WorkspaceSettings,
        *,
        client: Optional[httpx.Client] = None,
        capability: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.socket_path = (getattr(settings, "embedding_gateway_socket", "") or "").strip()
        self.base_url = (settings.embedding_gateway_url or "").strip().rstrip("/") or ("http://gateway" if self.socket_path else "")
        self.route = (settings.embedding_gateway_route or "").strip()  # WO-R3.2: no built-in route
        self.token = settings.embedding_gateway_token or _read_token(getattr(settings, "embedding_gateway_token_file", ""))
        self.batch_size = max(1, min(int(settings.embedding_batch_size), GATEWAY_MAX_BATCH))
        self.max_input_tokens = int(settings.embedding_max_input_tokens)
        self.timeout = float(settings.embedding_timeout_seconds)
        # CLOSE-02 U04-b: a question's embedding is short-bounded (then keyword) and goes before index batches.
        self.query_timeout = min(self.timeout, float(getattr(settings, "embedding_query_timeout_seconds", 5.0) or 5.0))
        self._queries = threading.Condition()
        self._queries_in_flight = 0
        self.capability = capability if capability is not None else load_embedding_capability(
            settings.embedding_capability_file or None
        )
        model, source = select_embedding_model(self.capability)
        self.model_id = model or ""
        self.capability_source = source
        self.dimension = int(settings.embedding_dimension)
        self._client = client
        self.profile: Optional[Dict[str, Any]] = None
        if not self.model_id and self.base_url and self.route and self.token:
            # WO-R34 D2: identity + dimension from the route's Gateway embedding profile (one call at build)
            self.profile = self._discover_profile()
            if self.profile and self.profile.get("available"):
                self.model_id = str(self.profile.get("model") or "")
                self.dimension = int(self.profile.get("dimensions") or self.dimension)
                self.batch_size = max(1, min(self.batch_size, int(self.profile.get("max_batch") or self.batch_size)))
                self.capability_source = "gateway_embedding_profile"
            elif self.profile is not None and self.profile.get("state") not in ("unreachable", "invalid"):
                # the Gateway answered: this route has no (enabled) embedding grant
                self.capability_source = f"embedding_profile_{self.profile.get('state') or 'unavailable'}"
        # WO-B01-S03 U3.1: the role is sent only as the profile declares it. A profile that declares
        # ``input_types`` carries the role as ``input_type`` and gets no text template; otherwise no
        # ``input_type`` is ever sent and a query template (profile first, then settings) is applied once.
        declared = (self.profile or {}).get("input_types")
        self.input_types = frozenset(t for t in declared if t in ("query", "passage")) if isinstance(declared, list) else frozenset()
        template = str((self.profile or {}).get("query_template") or getattr(settings, "embedding_query_template", "") or "")
        self.query_template = template if template.count("{query}") == 1 and "query" not in self.input_types else ""
        profile = self.profile or {}
        self.profile_facts = {k: profile.get(k) for k in (
            "profile_id", "model_config_id", "model_revision", "normalization", "distance_metric", "version",
            "capability_source", "dimension_source")} if profile.get("available") else {}
        # WO-B01-S03-HF01 WP-01: the Gateway's model identity (a string) joins the index identity;
        # DTA's structured identity is not used here so existing Desktop indexes keep their keys.
        if profile.get("available") and isinstance(profile.get("embedding_identity"), str):
            self.profile_facts["embedding_identity"] = profile["embedding_identity"]
        # A profile that says the model requires a role but declares none cannot be served correctly.
        self.input_type_required = bool(profile.get("input_type_required")) if profile.get("available") else False
        self.unavailable_reason = self._why_unavailable()
        self.available = self.unavailable_reason is None
        self.index_key = f"{self.model_id}:{self.dimension}"

    def _why_unavailable(self) -> Optional[str]:
        if not self.base_url:
            return "gateway_url_not_configured"
        if not self.route:
            return "gateway_route_not_configured"
        if not self.token:
            return "gateway_token_not_configured"
        if not self.model_id:
            return self.capability_source
        if getattr(self, "input_type_required", False) and not {"query", "passage"} <= set(self.input_types):
            return "embedding_input_type_contract"
        return None

    def _http_client(self) -> httpx.Client:
        if self.socket_path:
            return httpx.Client(transport=httpx.HTTPTransport(uds=self.socket_path), timeout=self.timeout, trust_env=False)
        return httpx.Client(timeout=self.timeout, trust_env=False)

    def _discover_profile(self) -> Optional[Dict[str, Any]]:
        client = self._client or self._http_client()
        try:
            response = client.get(f"{self.base_url}/internal/{self.route}/embedding-profile",
                                  headers={"Authorization": f"Bearer {self.token}"})
        except httpx.HTTPError:
            return {"available": False, "state": "unreachable"}
        finally:
            if self._client is None:
                client.close()
        if response.status_code == 404:
            return None  # older Gateway without profiles: keep the capability path
        try:
            payload = response.json()
        except ValueError:
            return {"available": False, "state": "invalid"}
        return payload if isinstance(payload, dict) else {"available": False, "state": "invalid"}

    def _endpoint(self) -> str:
        return f"{self.base_url}/internal/{self.route}/embeddings"

    def _post(self, client: httpx.Client, texts: Sequence[str], role: str = "passage") -> Tuple[List[List[float]], Optional[int]]:
        body: Dict[str, Any] = {"model": self.model_id, "input": list(texts)}
        if role in getattr(self, "input_types", ()):
            body["input_type"] = role  # declared by the profile; never guessed, never stripped on refusal
        try:
            response = client.post(
                self._endpoint(),
                json=body,
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
                **({"timeout": self.query_timeout} if (role == "query" or getattr(_QUERY_CONTEXT, "active", False))
                   and getattr(self, "query_timeout", None) else {}),
            )
        except httpx.TimeoutException as exc:  # CLOSE-02 U04-a: every transport failure is classified
            raise EmbeddingUnavailable("embedding_timeout") from exc
        except httpx.HTTPError as exc:
            raise EmbeddingUnavailable("embedding_connect_error") from exc
        if response.status_code >= 400:
            # Never silently retry a rate limit; the caller degrades with a visible reason.
            raise EmbeddingUnavailable(
                "gateway_rate_limited" if response.status_code == 429 else f"gateway_http_{response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise EmbeddingUnavailable("gateway_non_json") from exc
        vectors = _vectors_from_payload(payload)
        if len(vectors) != len(texts):
            raise EmbeddingUnavailable("gateway_count_mismatch")
        identity = payload.get("embedding_identity")
        if isinstance(identity, dict):
            fp = identity.get("fingerprint")
            prev = getattr(self, "embedding_identity", None)
            if isinstance(prev, dict) and prev.get("fingerprint") and fp and prev.get("fingerprint") != fp:
                raise EmbeddingUnavailable("embedding_identity_mismatch")
            self.embedding_identity = dict(identity)
            if isinstance(identity.get("dimensions"), int) and identity["dimensions"] > 0:
                dimensions = identity["dimensions"]
            else:
                dimensions = payload.get("dimensions")
        else:
            dimensions = payload.get("dimensions")
        return vectors, dimensions if isinstance(dimensions, int) and dimensions > 0 else (
            len(vectors[0]) if vectors else None
        )

    def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        return self._embed(texts, "passage")

    def _embed(self, texts: Sequence[str], role: str) -> List[List[float]]:
        if not self.available:
            raise EmbeddingUnavailable(self.unavailable_reason or "gateway_unavailable")
        client, owned = (self._client, False) if self._client is not None else (self._http_client(), True)
        vectors: List[List[float]] = []
        # CLOSE-02 U04-b: a question has priority even when its wire request is the passage request
        is_query = role == "query" or bool(getattr(_QUERY_CONTEXT, "active", False))
        if is_query:
            with self._queries:
                self._queries_in_flight += 1
        try:
            for start in range(0, len(texts), self.batch_size):
                batch = [text[: self.max_input_tokens * 4] for text in texts[start : start + self.batch_size]]
                if not batch:
                    continue
                if not is_query:
                    with self._queries:  # an index batch yields to a waiting question (bounded wait)
                        self._queries.wait_for(lambda: self._queries_in_flight == 0, timeout=self.query_timeout)
                batch_vectors, dimensions = self._post(client, batch, role)
                if dimensions and dimensions != self.dimension:
                    # The model owns its dimension. CLOSE-02 U04-c: a fingerprinted key is derived only by
                    # ensure_identity (under its lock), never overwritten here by an unfingerprinted one.
                    self.dimension = dimensions
                    if ":fp-" not in str(getattr(self, "index_key", "")):
                        self.index_key = f"{self.model_id}:{dimensions}"
                vectors.extend(_l2(vector) for vector in batch_vectors)
        finally:
            if is_query:
                with self._queries:
                    self._queries_in_flight -= 1
                    self._queries.notify_all()
            if owned:
                client.close()
        return vectors

    def embed_query(self, text: str) -> List[float]:
        # instruction-tuned models (e.g. Qwen3-Embedding) expect the task instruction on the query only
        query = apply_query_template(getattr(self, "query_template", ""), text)
        # role declared -> input_type=query; otherwise the wire request is the passage request (no input_type)
        if "query" in getattr(self, "input_types", ()):
            vectors = self._embed([query], "query")
        else:
            _QUERY_CONTEXT.active = True  # CLOSE-02 U04-b: same wire request, query priority and timeout
            try:
                vectors = self.embed_documents([query])
            finally:
                _QUERY_CONTEXT.active = False
        if not vectors:
            raise EmbeddingUnavailable("empty_embedding")
        return vectors[0]


def apply_query_template(template: str, text: str) -> str:
    """Apply a ``{query}`` template exactly once (WO-B01-S03 C-1): a text that already carries the
    template's prefix and suffix is not wrapped again; no template means the raw text."""

    if not template or template.count("{query}") != 1:
        return text
    head, tail = template.split("{query}")
    if (head or tail) and text.startswith(head) and text.endswith(tail):
        return text
    return head + text + tail


def _read_token(path: str) -> str:
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _vectors_from_payload(payload: Any) -> List[List[float]]:
    """Both provider shapes the Gateway normalises: ``embeddings`` and ``data[]``."""

    if not isinstance(payload, dict):
        raise EmbeddingUnavailable("gateway_invalid_payload")
    raw = payload.get("embeddings")
    if isinstance(raw, list):
        return [[float(value) for value in vector] for vector in raw if isinstance(vector, list)]
    items = payload.get("data")
    if isinstance(items, list):
        ordered = sorted(items, key=lambda item: item.get("index", 0) if isinstance(item, dict) else 0)
        return [
            [float(value) for value in item["embedding"]]
            for item in ordered
            if isinstance(item, dict) and isinstance(item.get("embedding"), list)
        ]
    raise EmbeddingUnavailable("gateway_invalid_payload")


def build_embedder(settings: WorkspaceSettings) -> EmbeddingProvider:
    mode = (settings.embedding_provider or "auto").strip().lower()
    if mode == "local":
        return LocalHashEmbeddingProvider(settings)
    if mode in {"remote", "openai", "ollama", "http"}:
        return RemoteEmbeddingProvider(settings)
    if mode == "gateway":
        return GatewayEmbeddingProvider(settings)
    # auto: an explicitly configured remote endpoint wins, then the Gateway capability path,
    # then the offline local provider.
    if (settings.embedding_url or "").strip():
        return RemoteEmbeddingProvider(settings)
    gateway = GatewayEmbeddingProvider(settings)
    if gateway.available:
        return gateway
    return LocalHashEmbeddingProvider(settings)
