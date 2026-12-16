"""ADR-0017: Dynamic Tool Provider Sync, Tool Profiles, and Service Bindings."""
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from app.config import settings

POLICY_PATH = Path(os.environ.get(
    "AGCORE_TOOL_POLICY_FILE",
    os.path.join(os.environ.get("AGCORE_STATE_DIR", "/var/lib/hd2lab-agcore"), "tool_policy.json"),
))
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
VALID_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")

BUILTIN_TOOLS = [
    "system.echo",
    "system.evidence_restore",
    "system.get_datetime",
    "math.calculate",
    "text.measure",
    "document.get_outline",
    "document.read_section",
    "document.search",
    "document.read_chunk",
    "document.get_figure_info",
    # R2 Canvas artifact tools (registered additively; add to a profile to expose them)
    "canvas.create_artifact",
    "canvas.read_artifact",
    "canvas.list_artifacts",
    "canvas.propose_edit",
    "canvas.apply_edit",
    "canvas.list_revisions",
    "canvas.restore_revision",
    "canvas.export_artifact",
    # WO-C18 workspace-aware tools (their own opt-in switch: AGCORE_CANVAS_WORKSPACE_TOOLS_ENABLED)
    "canvas.save_to_workspace",
    "canvas.load_from_workspace",
    # R2 Workspace Agent tools (11 tools, opt-in via AGCORE_WORKSPACE_ENABLED; CP-03)
    "workspace_list_files",
    "workspace_find_files",
    "workspace_get_file_info",
    "workspace_read_file",
    "workspace_view_page",
    "workspace_search_text",
    "workspace_retrieve",
    "workspace_create_file",
    "workspace_create_document",
    "workspace_update_document",
    "workspace_patch_file",
    "workspace_move_file",
    "workspace_delete_file",
    "workspace_create_directory",
    # WO-R33 WP-06: read-only render & judge of a workspace artifact (workflow capability)
    "artifact.verify",
]

WORKSPACE_TOOLS = {
    "workspace_list_files",
    "workspace_find_files",
    "workspace_get_file_info",
    "workspace_read_file",
    "workspace_view_page",
    "workspace_search_text",
    "workspace_retrieve",
    "workspace_create_file",
    "workspace_create_document",
    "workspace_update_document",
    "workspace_patch_file",
    "workspace_move_file",
    "workspace_delete_file",
    "workspace_create_directory",
    "artifact.verify",
}

CANVAS_WORKSPACE_TOOLS = {
    "canvas.save_to_workspace",
    "canvas.load_from_workspace",
}

DEFAULT_POLICY: Dict[str, Any] = {
    "schema": 1,
    "providers": {
        "builtin": {
            "id": "builtin",
            "label": "AGCore 내장 도구",
            "kind": "builtin",
            "enabled": True,
            "base_url": None,
            "manifest_path": None,
            "auth_preset": "none",
            "last_sync_at": None,
            "last_sync_ok": True,
            "last_error": None,
            "tools": [],
        },
        "agtools": {
            "id": "agtools",
            "label": "AGTools (문서 · 웹 검색)",
            "kind": "http",
            "enabled": True,
            "base_url": "http://127.0.0.1:8006",
            "manifest_path": "/api/v1/tools/manifest",
            "auth_preset": "agtools_service_token",
            "last_sync_at": None,
            "last_sync_ok": None,
            "last_error": None,
            "tools": [],
        },
    },
    "profiles": {
        "admin-full": {
            "id": "admin-full",
            "name": "관리자 전체 (문서 + 웹 검색)",
            "description": "관리자·베타용 전체 도구 프로파일",
            "tools": [
                "document.get_outline",
                "document.read_section",
                "document.search",
                "document.read_chunk",
                "document.get_figure_info",
                "web.search",
                "math.calculate",
                "text.measure",
                "system.get_datetime",
                "system.evidence_restore",
                "system.delegate",
                "project.memory_save",
                "project.skill_draft_save",
                "project.workflow_draft_save",
                "project.item_activate",
                # R2 Workspace & Canvas tools (feature-flag gated in is_tool_allowed; CP-03)
                "workspace_list_files",
                "workspace_find_files",
                "workspace_get_file_info",
                "workspace_read_file",
                "workspace_view_page",
                "workspace_search_text",
                "workspace_retrieve",
                "workspace_create_file",
                "workspace_create_document",
                "workspace_update_document",
                "workspace_patch_file",
                "workspace_move_file",
                "workspace_delete_file",
                "workspace_create_directory",
                "canvas.create_artifact",
                "canvas.read_artifact",
                "canvas.list_artifacts",
                "canvas.propose_edit",
                "canvas.list_revisions",
                "canvas.restore_revision",
                "canvas.export_artifact",
                "canvas.save_to_workspace",
                "canvas.load_from_workspace",
                "artifact.verify",
                # R3 Office capabilities (AGTools unified manifest)
                "office.xlsx.analyze",
                "office.docx.compare",
                "office.pptx.generate",
                # HF03 WP-A (v4): AGTools manifest tools the full profile omitted (U11)
                "web.fetch",
                "docx.to_markdown",
                "docx.from_markdown",
            ],
            "max_tool_calls": 16,
        },
        "public-safe": {
            "id": "public-safe",
            "name": "공개 기본 (웹 검색 OFF)",
            "description": "공개 /HD2AI/용 분리 프로파일 (콘솔에서 권한 조정 가능)",
            "tools": [
                "document.get_outline",
                "document.read_section",
                "document.search",
                "document.read_chunk",
                "document.get_figure_info",
                "math.calculate",
                "text.measure",
                "system.get_datetime",
                "system.evidence_restore",
                "system.delegate",
                "project.memory_save",
                "project.skill_draft_save",
                "project.workflow_draft_save",
                "project.item_activate",
            ],
            "max_tool_calls": 10,
        },
        "chat-only": {
            "id": "chat-only",
            "name": "도구 없음 (순수 대화)",
            "description": "모든 도구를 비활성화하는 경량 프로파일",
            "tools": [],
            "max_tool_calls": 1,
        },
    },
    # WO-R3.2: the first-boot policy binds no product service. A deployment names its own
    # ``service=profile`` pairs in AGCORE_TOOL_POLICY_SERVICE_BINDINGS (or edits the stored policy);
    # an unbound service is refused (NG-03 C).
    "service_bindings": {},
}


def _seed_service_bindings(raw: str) -> Dict[str, str]:
    bindings: Dict[str, str] = {}
    for item in (raw or "").split(","):
        service, sep, profile = item.partition("=")
        if sep and service.strip() and profile.strip():
            bindings[service.strip()] = profile.strip()
    return bindings


DEFAULT_POLICY["service_bindings"] = _seed_service_bindings(os.environ.get("AGCORE_TOOL_POLICY_SERVICE_BINDINGS", ""))


def validate_provider_url(base_url: str) -> str:
    parsed = urlsplit(base_url.strip())
    if parsed.scheme not in ("http", "https") or parsed.hostname not in ALLOWED_HOSTS:
        raise ValueError("SSRF 방지 정책상 등록 가능한 호스트(127.0.0.1, localhost)만 허용됩니다.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("유효하지 않은 공급자 URL 형식입니다.")
    return base_url.strip().rstrip("/")


def auth_headers(auth_preset: str, service_id: Optional[str] = None, owner_id: Optional[str] = None) -> Dict[str, str]:
    if auth_preset == "agtools_service_token":
        from app.core.auth import current_execution_scope, is_agtools_token_valid

        if not settings.AGTOOLS_ENABLED:
            raise RuntimeError("agtools_disabled")
        if not is_agtools_token_valid(settings.AGTOOLS_TOKEN):
            raise RuntimeError("agtools_token_missing_or_invalid")
        scope = current_execution_scope.get()
        if scope is not None:
            resolved_tenant = scope.tenant_id
            resolved_owner = scope.owner_id
        else:
            resolved_tenant = "public_tenant" if service_id == "hd2ai-public" else settings.AGTOOLS_TENANT
            resolved_owner = owner_id or "agcore_sync"
        return {
            "X-Service-Token": settings.AGTOOLS_TOKEN.strip(),
            "X-Tenant-Id": resolved_tenant,
            "X-Owner-Id": resolved_owner,
            "X-Access-Scope": "private",
        }
    return {}


POLICY_MIGRATION_VERSION = 5
#: HF03 WP-A: the managed default AGTools address; the deployment's AGCORE_AGTOOLS_URL replaces it.
MANAGED_AGTOOLS_BASE_URL = "http://127.0.0.1:8006"
_S05_HF02_MANAGED_DEFAULT_TOOLS = (
    "system.delegate",
    "project.memory_save",
    "project.skill_draft_save",
    "project.workflow_draft_save",
)
# Each migration step adds only its own tools, so a tool a user removed in an earlier version is
# never re-added by a later step (FIX-10 adds the thin activation tool in v3).
_MANAGED_TOOLS_BY_VERSION = {
    2: _S05_HF02_MANAGED_DEFAULT_TOOLS,
    3: ("project.item_activate",),
    # HF03 WP-A (U11): AGTools manifest tools the managed full profile never listed.
    4: ("web.fetch", "docx.to_markdown", "docx.from_markdown"),
    # CLOSE-02 A2-b: the read-only length measurement (a "N자" answer comes from it, not an estimate).
    5: ("text.measure",),
}


def deployment_agtools_base_url() -> Optional[str]:
    """The AGTools address the deployment declared (AGCORE_AGTOOLS_URL), as a provider base URL."""
    raw = os.environ.get("AGCORE_AGTOOLS_URL", "").strip().rstrip("/")
    if not raw:
        return None
    if raw.endswith("/api/v1"):
        raw = raw[: -len("/api/v1")].rstrip("/")
    try:
        return validate_provider_url(raw)
    except ValueError:
        return None


def resolve_managed_provider_url(provider_id: str, prov: Dict[str, Any]) -> bool:
    """HF03 WP-A (U11): the managed ``agtools`` provider follows the deployment's declared address.

    QA5 stored the first-boot default (:8006) while the desktop runs AGTools on its own port, so every
    manifest sync failed and no AGTools tool was ever registered. Only the managed default (or an
    address this function itself recorded) is replaced; an address an administrator set is kept.
    """
    if provider_id != "agtools" or prov.get("kind") != "http":
        return False
    if prov.get("base_url_source") == "admin":
        return False
    if prov.get("base_url") not in (None, "", MANAGED_AGTOOLS_BASE_URL) and prov.get("base_url_source") != "deployment":
        return False
    declared = deployment_agtools_base_url()
    if not declared or declared == prov.get("base_url"):
        return False
    prov["base_url"] = declared
    prov["base_url_source"] = "deployment"
    return True


class ToolPolicyStore:
    def __init__(self, path: Path = POLICY_PATH):
        self.path = path
        self._cache: Optional[Dict[str, Any]] = None
        self._mtime: float = -1.0

    @staticmethod
    def _migrate_policy_once(data: Dict[str, Any]) -> bool:
        """WP-2 §6.3: Versioned 1-time idempotent migration for managed default profiles.

        Respects custom profiles and explicitly disabled capabilities; never re-adds
        capabilities on subsequent restarts once migration_version >= POLICY_MIGRATION_VERSION.
        """
        current_ver = int(data.get("migration_version") or 0)
        if current_ver >= POLICY_MIGRATION_VERSION:
            return False
        profiles = data.get("profiles")
        if isinstance(profiles, dict):
            admin_full = profiles.get("admin-full")
            if isinstance(admin_full, dict) and not admin_full.get("custom"):
                tools = list(admin_full.get("tools") or [])
                disabled = set(admin_full.get("disabled_tools") or [])
                for version in range(current_ver + 1, POLICY_MIGRATION_VERSION + 1):
                    for cap in _MANAGED_TOOLS_BY_VERSION.get(version, ()):
                        if cap not in tools and cap not in disabled:
                            tools.append(cap)
                admin_full["tools"] = tools
        data["migration_version"] = POLICY_MIGRATION_VERSION
        return True

    def load(self) -> Dict[str, Any]:
        if self.path.exists():
            mtime = self.path.stat().st_mtime
            if self._cache is not None and mtime == self._mtime:
                return self._cache
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "providers" in data and "profiles" in data:
                    if self._migrate_policy_once(data):
                        try:
                            return self.save(data)
                        except OSError:
                            pass
                    self._cache = data
                    self._mtime = mtime
                    return data
            except Exception:
                pass
        data = json.loads(json.dumps(DEFAULT_POLICY, ensure_ascii=False))
        data["migration_version"] = POLICY_MIGRATION_VERSION
        try:
            self.save(data)
        except OSError:
            self._cache = data
        return data

    def save(self, data: Dict[str, Any]) -> Dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False, mode="w", encoding="utf-8") as tf:
            json.dump(data, tf, ensure_ascii=False, indent=2)
            tf.flush()
            os.fsync(tf.fileno())
            tmp = Path(tf.name)
        os.chmod(tmp, 0o644)
        tmp.replace(self.path)
        self._cache = data
        self._mtime = self.path.stat().st_mtime
        return data

    def is_tool_allowed(self, tool_name: str, service_id: Optional[str]) -> Tuple[bool, Optional[str]]:
        policy = self.load()
        # Check provider-level enabled state for dynamic/builtin tools
        providers = policy.get("providers", {})
        if tool_name in BUILTIN_TOOLS:
            if not providers.get("builtin", {}).get("enabled", True):
                return False, "builtin_provider_disabled"
            # CP-02 / CP-03 / R2-INT-FIX-02: Feature-flag & per-service allowlist gating for R2 tools
            if service_id:
                if tool_name in WORKSPACE_TOOLS:
                    from app.config import is_workspace_enabled, is_workspace_enabled_for_service

                    if not is_workspace_enabled():
                        return False, "workspace_disabled"
                    if not is_workspace_enabled_for_service(service_id):
                        return False, "workspace_disabled_for_service"
                if tool_name.startswith("canvas."):
                    from app.config import (
                        is_canvas_tools_enabled,
                        is_canvas_tools_enabled_for_service,
                        is_workspace_enabled,
                        is_workspace_enabled_for_service,
                    )

                    if not is_canvas_tools_enabled():
                        return False, "canvas_tools_disabled"
                    if not is_canvas_tools_enabled_for_service(service_id):
                        return False, "canvas_tools_disabled_for_service"
                    if tool_name in CANVAS_WORKSPACE_TOOLS:
                        if not is_workspace_enabled():
                            return False, "workspace_disabled"
                        if not is_workspace_enabled_for_service(service_id):
                            return False, "workspace_disabled_for_service"
            # NG-01: Respect global AGTOOLS_ENABLED switch across all document.* tools
            if tool_name.startswith("document.") and not settings.AGTOOLS_ENABLED:
                return False, "agtools_disabled"
            # If document.* is globally disabled in agtools manifest (when synced), respect it
            agtools = providers.get("agtools", {})
            if tool_name.startswith("document.") and agtools.get("enabled") is False:
                return False, "agtools_provider_disabled"
            if tool_name.startswith("document.") and agtools.get("last_sync_ok") is True:
                synced_names = {t.get("name") for t in agtools.get("tools", [])}
                if tool_name in ("document.get_outline", "document.search", "document.read_chunk") and tool_name not in synced_names:
                    return False, "tool_globally_disabled"
        else:
            # CR-01.5: Only block tools belonging to agtools when AGTOOLS_ENABLED=False (never block independent providers)
            agtools_names = {t.get("name") for t in (providers.get("agtools", {}).get("tools") or [])}
            if not settings.AGTOOLS_ENABLED and tool_name in agtools_names:
                return False, "agtools_disabled"
        if not service_id:
            return True, None
        profile_id = policy.get("service_bindings", {}).get(service_id)
        if not profile_id:
            # NG-03 C: Unregistered service MUST fail-closed (no implicit public-safe fallback!)
            return False, "unregistered_service"
        profile = policy.get("profiles", {}).get(profile_id)
        if not profile:
            return False, "profile_not_found"
        allowed = set(profile.get("tools") or [])
        if tool_name not in allowed:
            return False, f"disallowed_by_profile:{profile_id}"
        return True, None

    def is_registered_service(self, service_id: Optional[str]) -> bool:
        """HF-01: Returns True iff service_id is explicitly registered in service_bindings."""
        if not service_id:
            return False
        policy = self.load()
        return bool((policy.get("service_bindings") or {}).get(service_id))

    def allowed_tools_for_service(self, service_id: Optional[str]) -> List[str]:
        policy = self.load()
        if not service_id:
            return []
        profile_id = policy.get("service_bindings", {}).get(service_id)
        if not profile_id:
            # HF-01: Never fall back to public-safe for unregistered services
            return []
        profile = policy.get("profiles", {}).get(profile_id, {})
        return [t for t in (profile.get("tools") or []) if self.is_tool_allowed(t, service_id)[0]]

    async def sync_provider(self, provider_id: str, tool_registry: Any) -> Dict[str, Any]:
        policy = self.load()
        prov = policy.get("providers", {}).get(provider_id)
        if not prov:
            raise KeyError(f"Unknown provider: {provider_id}")
        if prov.get("kind") != "http":
            prov["last_sync_at"] = time.time()
            prov["last_sync_ok"] = True
            prov["last_error"] = None
            self.save(policy)
            return prov

        # Remove previously synced dynamic http tools from this provider
        for prev in list(prov.get("tools") or []):
            if prev.get("kind") == "http":
                tool_registry.unregister(prev["name"])

        if provider_id == "agtools" and not settings.AGTOOLS_ENABLED:
            prov["tools"] = []
            prov["last_sync_at"] = time.time()
            prov["last_sync_ok"] = True
            prov["last_error"] = "agtools_disabled"
            try:
                self.save(policy)
            except OSError:
                pass
            return prov

        if not prov.get("enabled", True):
            prov["tools"] = []
            prov["last_sync_at"] = time.time()
            prov["last_sync_ok"] = True
            prov["last_error"] = "disabled"
            self.save(policy)
            return prov

        resolve_managed_provider_url(provider_id, prov)
        base_url = validate_provider_url(prov["base_url"])
        manifest_path = prov.get("manifest_path") or "/api/v1/tools/manifest"
        url = base_url + manifest_path
        headers = auth_headers(prov.get("auth_preset") or "none")
        try:
            if prov.get("id") == "agtools" and not settings.AGTOOLS_ENABLED:
                return prov
            if not prov.get("enabled", True):
                return prov
            from app.tools.dynamic_discovery import DynamicCapabilityDiscovery

            discovery = DynamicCapabilityDiscovery(
                tool_registry,
                agtools_base_url=prov.get("base_url") or "",
            )
            await discovery.sync_agtools_from_http(
                manifest_path=prov.get("manifest_path") or "/api/v1/tools/manifest",
                manifest_group=str(prov.get("id") or "agtools"),
                headers=headers,
            )
            prov["tools"] = [
                {
                    "name": spec.qualified_name,
                    "description": spec.description,
                    "is_read_only": spec.is_read_only,
                    "kind": "http",
                    "enabled": True,
                }
                for spec in tool_registry.list_specs(source="agtools")
            ]
            prov["last_sync_at"] = time.time()
            prov["last_sync_ok"] = True
            prov["last_error"] = None
            try:
                self.save(policy)
            except OSError:
                self._cache = policy
            return prov
        except Exception as exc:
            prov["last_sync_at"] = time.time()
            prov["last_sync_ok"] = False
            prov["last_error"] = str(exc)
            try:
                self.save(policy)
            except OSError:
                self._cache = policy
            return prov

    async def sync_all(self, tool_registry: Any) -> Dict[str, Any]:
        policy = self.load()
        for pid in list(policy.get("providers", {}).keys()):
            await self.sync_provider(pid, tool_registry)
        return self.load()


tool_policy = ToolPolicyStore()
