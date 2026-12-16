"""WO-B01-S05-UAT-HF02 (WP-1) · Managed Authoring Tools on Existing ProjectCustomizations.

Preserves `ensure_agent_writable_path()` blocking raw `.agcore/**` writes while
exposing governed, schema-validated authoring capabilities through UnifiedToolRegistry:
- `project.memory_save`        -> Workspace Memory create/update (secret-scanned, scoped)
- `project.skill_draft_save`   -> Skill Draft create/update (ALWAYS draft=True, inactive)
- `project.workflow_draft_save`-> Workflow Draft create/update (ALWAYS draft=True, inactive)

All tools declare `permission="write"` and `side_effect="write"`, so read-only
delegated subagents are automatically denied and existing Approval + Effect Ledger apply.
"""
from __future__ import annotations

import functools
import json
import re
from typing import Any, Dict, Optional

from app.core.auth import current_execution_scope
from app.library.project import ProjectError, get_project_customizations
from app.workflow.omni_tools import OmniToolError


def _managed_state(fn):
    """CLOSE-04 F03: managed authoring reads/writes its own `.agcore` control files.

    A run pins the revisions of workspace files it may cite as evidence (``pins.py``). Those pins must
    not apply to the managed authoring control plane: every change there is already bound by
    ``expected_content_hash`` / the full activation checksum under the workspace lock. Without this, the
    agent could not update or activate any draft that existed before the run started.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        from app.workspace.pins import current_run_reference_pins

        token = current_run_reference_pins.set(None)
        try:
            return fn(*args, **kwargs)
        finally:
            current_run_reference_pins.reset(token)
    return wrapper


def _require_scope() -> Any:
    scope = current_execution_scope.get()
    if scope is None or not getattr(scope, "authenticated", False):
        raise OmniToolError("authentication_required", "Authenticated caller scope is required.", retryable=False)
    return scope


# FIX-10: authoring mistakes the model can fix (format, id, stale hash) are recoverable with the
# exact contract; scope/permission/secret failures stay terminal.
_RECOVERABLE = {"validation_failed", "invalid_item_id", "edit_conflict", "already_exists", "invalid_arguments"}
_FIX_HINTS = {
    "skills": ("SKILL.md must start with YAML frontmatter between '---' lines containing name (equal to skill_id), "
               "version (e.g. 1.0.0) and description, followed by a non-empty Markdown body. skill_id: lowercase "
               "letters, digits, '-' or '_' (2-64 chars)."),
    "workflows": ("definition must be an agcore.workflow/1 object with id (equal to workflow_id; lowercase "
                  "letters, digits, '-'), version (e.g. 1.0.0), name and a non-empty steps list of "
                  "{step_id, name, capability}."),
}


def _map_project_error(exc: ProjectError, kind: Optional[str] = None) -> OmniToolError:
    context = dict(getattr(exc, "context", {}) or {})
    recoverable = exc.code in _RECOVERABLE
    if recoverable and kind in _FIX_HINTS:
        context["contract"] = _FIX_HINTS[kind]
    if exc.code == "edit_conflict":
        context["hint"] = "Read the current content hash and pass it as expected_content_hash."
    message = str(exc) + (f" | Fix: {_FIX_HINTS[kind]}" if recoverable and kind in _FIX_HINTS else "")
    return OmniToolError(exc.code, message, retryable=recoverable, context=context)


def _verified_readback(project: Any, workspace_id: str, scope: Any, rel: str, text: str,
                       saved: Dict[str, Any]) -> Dict[str, Any]:
    """FIX-10: a save is complete only when the stored bytes read back with the reported hash."""
    readback = project.read(workspace_id, scope, rel)
    if readback is None or readback["text"] != text or readback["content_hash"] != saved.get("content_hash"):
        raise OmniToolError("readback_mismatch", f"The saved file {rel} did not read back as written.",
                            retryable=False)
    return readback


@_managed_state
def project_memory_save(
    workspace_id: str,
    title: str,
    body: str,
    category: str = "decisions",
    entry_id: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Create or update a Workspace Memory entry via ProjectCustomizations (secret-scanned)."""
    scope = _require_scope()
    project = get_project_customizations()
    try:
        if entry_id:
            result = project.update_memory(
                workspace_id, scope, entry_id, title=title, body=body, category=category,
            )
        else:
            result = project.add_memory(
                workspace_id, scope, category=category, title=title, body=body,
                source="agent_managed_authoring", verified=False, force=force,
            )
        # FIX-10: read back the entry itself (id, title and body), not only the save result.
        entries = project.memory_entries(workspace_id, scope)
        saved_id = (result.get("entry") or {}).get("id") or entry_id
        stored = next((e for e in entries if e.get("id") == saved_id), None) if saved_id else None
        if stored is None or stored.get("title") != title or (stored.get("body") or "").strip() != body.strip():
            raise OmniToolError("readback_mismatch", "The memory entry did not read back as written.", retryable=False)
        return {"saved": True, "verified": True, "kind": "memory", **result}
    except ProjectError as exc:
        raise _map_project_error(exc) from exc


@_managed_state
def project_skill_draft_save(
    workspace_id: str,
    skill_id: str,
    text: str,
    expected_content_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """Create or update a Workspace Skill Draft (ALWAYS draft=True; activation requires user approval)."""
    scope = _require_scope()
    project = get_project_customizations()
    try:
        saved = project.save_item(
            workspace_id, scope, "skills", skill_id, text,
            draft=True, expected_content_hash=expected_content_hash,
        )
        rel = project.item_path("skills", skill_id)
        readback = _verified_readback(project, workspace_id, scope, rel, text, saved)
        return {
            "saved": True,
            "verified": True,
            "kind": "skills",
            "item_id": skill_id,
            "draft": True,
            "active": False,
            "content_hash": readback["content_hash"],
            "revision": readback.get("revision"),
            "path": rel,
            "validation": saved.get("validation"),
            "next": "To make it usable, call project.item_activate with this content_hash (separate approval).",
        }
    except ProjectError as exc:
        raise _map_project_error(exc, "skills") from exc


@_managed_state
def project_workflow_draft_save(
    workspace_id: str,
    workflow_id: str,
    definition: Any,
    expected_content_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """Create or update a Workspace Workflow Draft (ALWAYS draft=True; activation requires user approval)."""
    scope = _require_scope()
    project = get_project_customizations()
    if isinstance(definition, dict):
        # Strip any caller-supplied activation bypass fields (§5.4)
        clean_def = {k: v for k, v in definition.items() if k not in {"enabled", "active", "auto_activate"}}
        # FIX-10: fill only absent envelope fields that the tool call already determines.
        clean_def.setdefault("schema", "agcore.workflow/1")
        clean_def.setdefault("id", workflow_id)
        text = json.dumps(clean_def, ensure_ascii=False, indent=2)
    elif isinstance(definition, str):
        text = definition
    else:
        raise OmniToolError("invalid_arguments", "definition must be a JSON object or string.", retryable=False)
    try:
        saved = project.save_item(
            workspace_id, scope, "workflows", workflow_id, text,
            draft=True, expected_content_hash=expected_content_hash,
        )
        rel = project.item_path("workflows", workflow_id)
        readback = _verified_readback(project, workspace_id, scope, rel, text, saved)
        return {
            "saved": True,
            "verified": True,
            "kind": "workflows",
            "item_id": workflow_id,
            "draft": True,
            "active": False,
            "content_hash": readback["content_hash"],
            "revision": readback.get("revision"),
            "path": rel,
            "validation": saved.get("validation"),
            "next": "To make it usable, call project.item_activate with this content_hash (separate approval).",
        }
    except ProjectError as exc:
        raise _map_project_error(exc, "workflows") from exc


@_managed_state
def project_item_activate(
    workspace_id: str,
    kind: str,
    item_id: str,
    expected_content_hash: str,
    enabled: bool = True,
    configuration_checksum: Optional[str] = None,
) -> Dict[str, Any]:
    """FIX-10: thin Agent path over the existing managed activation (ProjectCustomizations.set_item_enabled).

    Runs only after its own explicit human approval (approval_required); the approved arguments bind the
    exact item and content hash, so a changed draft cannot be activated with a stale approval. Learning
    candidates keep their evaluated promotion path. The result is read back from the runtime catalogue.
    """
    from app.library.definitions import checksum_files
    from app.workflow.safety import classify_principal

    scope = _require_scope()
    if classify_principal(scope) != "user":
        raise OmniToolError("human_author_required", "Activation must be approved by a human user.", retryable=False)
    if kind not in ("skills", "workflows"):
        raise OmniToolError("invalid_arguments", "kind must be 'skills' or 'workflows'.", retryable=True)
    from app.library.learning_s05 import PREFIX

    if enabled and item_id.startswith(PREFIX):
        # Learning candidates keep their evaluated promotion path (checked before any approval binding).
        raise OmniToolError("learning_evaluation_required", "Learning candidates use the evaluated promotion path.",
                            retryable=False)
    project = get_project_customizations()
    bound = _approved_activation_checksum() if enabled else None
    if enabled and configuration_checksum and bound and configuration_checksum != bound:
        raise OmniToolError("activation_content_changed", "The approved content differs from configuration_checksum.",
                            retryable=True, context={"effect": "not_applied", "stage": "approval_binding"})
    if enabled and not bound:
        raise OmniToolError("activation_binding_missing",
                            "This activation approval is not bound to the full content that would go live. "
                            "Request the activation again so the human can approve the current content.",
                            retryable=True, context={"effect": "not_applied", "stage": "approval_binding"})
    try:
        result = project.set_item_enabled(workspace_id, scope, kind, item_id, enabled=bool(enabled),
                                          expected_content_hash=expected_content_hash,
                                          expected_active_checksum=bound)
        rel = project.item_path(kind, item_id)
        current = project.read(workspace_id, scope, rel)
        files = _activation_files(project, workspace_id, scope, kind, item_id, current)
        active = bool(files) and project.item_enabled(workspace_id, scope, kind, item_id, files)
        if (active != bool(enabled) or current is None or current["content_hash"] != expected_content_hash
                or (bound and checksum_files(files) != bound)):
            raise OmniToolError("readback_mismatch", f"{kind}/{item_id} activation state did not read back.",
                                retryable=False)
        refreshed = _refresh_runtime_catalogue(workspace_id, scope, kind, item_id)
        return {"kind": kind, "item_id": item_id, "active": active, "verified": True,
                "content_hash": result.get("content_hash"), "active_checksum": checksum_files(files) if active else None,
                "runtime_visible": refreshed}
    except ProjectError as exc:
        if exc.code == "activation_content_changed":
            raise _content_changed(workspace_id, scope, kind, item_id) from exc
        raise _map_project_error(exc, kind) from exc


def _content_changed(workspace_id: str, scope: Any, kind: str, item_id: str) -> OmniToolError:
    current = activation_binding(workspace_id, scope, kind, item_id)
    return OmniToolError(
        "activation_content_changed",
        f"{kind}/{item_id} changed after the human approved its activation (for example a reference file). "
        "Nothing was activated. Re-read and verify the current files, then call project.item_activate again "
        "with configuration_checksum set to current_configuration_checksum, so the human approves what will "
        "actually go live.",
        retryable=True,
        context={"effect": "not_applied", "stage": "approval_binding",
                 "current_configuration_checksum": current["checksum"] if current else None,
                 "current_files": sorted(current["files"]) if current else []})


def _approved_activation_checksum() -> Optional[str]:
    """The full-configuration checksum recorded when the human was shown this activation (server-side)."""
    from app.runtime.task_state import active_task_run

    state = active_task_run.get()
    runtime = getattr(state, "shared_runtime", None) if state is not None else None
    bindings = getattr(runtime, "approval_content_checksums", None) or {}
    return bindings.get("project.item_activate")


def _refresh_runtime_catalogue(workspace_id: str, scope: Any, kind: str, item_id: str) -> Optional[bool]:
    """Re-read the scoped runtime catalogue (the same read-back the Manager API performs)."""
    try:
        from app.api.customizations import runtime_view

        view = runtime_view(workspace_id, scope)
    except Exception:  # noqa: BLE001 - activation is stored; visibility is reported, not assumed
        return None
    if kind == "skills":
        return item_id in {str(name) for name in (view.get("skills") or {}).get("registered", [])}
    return item_id in {str(item.get("id")) for item in view.get("workflows", []) if isinstance(item, dict)}


# --- FIX-10: read-only preflight, run BEFORE the approval request ---------------------------
# Format, id and hash checks happen before a human is asked, so an approval is never spent on content
# that cannot be saved. A preflight failure is a recoverable tool error with no effect (nothing was
# claimed in the ledger), so the model can correct the call and ask again.
_SKILL_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_WORKFLOW_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")


def _refuse(code: str, message: str, kind: Optional[str] = None, *, retryable: bool = True,
            **context: Any) -> OmniToolError:
    hint = _FIX_HINTS.get(kind or "")
    return OmniToolError(code, message + (f" | Fix: {hint}" if hint and retryable else ""), retryable=retryable,
                         context={**context, "effect": "not_applied", "stage": "preflight"})


def _workflow_text(workflow_id: str, definition: Any) -> str:
    if isinstance(definition, dict):
        clean_def = {k: v for k, v in definition.items() if k not in {"enabled", "active", "auto_activate"}}
        clean_def.setdefault("schema", "agcore.workflow/1")
        clean_def.setdefault("id", workflow_id)
        return json.dumps(clean_def, ensure_ascii=False, indent=2)
    if isinstance(definition, str):
        return definition
    raise _refuse("invalid_arguments", "definition must be a JSON object or string.", "workflows")


def _preflight_item(kind: str, args: Dict[str, Any], item_id: str, text: str) -> None:
    scope = _require_scope()
    pattern = _SKILL_ID if kind == "skills" else _WORKFLOW_ID
    if not pattern.match(item_id or ""):
        raise _refuse("invalid_item_id", f"{item_id!r} is not a valid {kind[:-1]} id.", kind)
    project = get_project_customizations()
    workspace_id = str(args.get("workspace_id") or "")
    try:
        preview = project.preview_item(workspace_id, scope, kind, item_id, text)
        current = project.read(workspace_id, scope, project.item_path(kind, item_id))
    except ProjectError as exc:
        raise _refuse(exc.code, str(exc), retryable=False) from exc
    if not preview["ok"]:
        errors = preview["validation"]["errors"][:5]
        raise _refuse("validation_failed", "; ".join(errors), kind, errors=errors)
    expected = args.get("expected_content_hash")
    if current is not None and current["content_hash"] != expected:
        raise _refuse("edit_conflict", f"{kind}/{item_id} already exists; pass its current content hash as "
                      "expected_content_hash to update it.", kind, current_content_hash=current["content_hash"])


@_managed_state
def _preflight_skill(args: Dict[str, Any]) -> None:
    _preflight_item("skills", args, str(args.get("skill_id") or ""), str(args.get("text") or ""))


@_managed_state
def _preflight_workflow(args: Dict[str, Any]) -> None:
    workflow_id = str(args.get("workflow_id") or "")
    _preflight_item("workflows", args, workflow_id, _workflow_text(workflow_id, args.get("definition")))


@_managed_state
def _preflight_memory(args: Dict[str, Any]) -> None:
    from app.library.project import MEMORY_CATEGORIES
    from app.library.secret_scan import find_secrets

    _require_scope()
    category = args.get("category") or "decisions"
    if category not in MEMORY_CATEGORIES:
        raise _refuse("invalid_arguments", f"category must be one of {', '.join(MEMORY_CATEGORIES)}.")
    if find_secrets(f"{args.get('title') or ''}\n{args.get('body') or ''}"):
        raise _refuse("credential_not_allowed", "Remove credentials or secrets before saving to memory.")


@_managed_state
def _preflight_activate(args: Dict[str, Any]) -> None:
    from app.library.definitions import validate_item
    from app.library.learning_s05 import PREFIX

    scope = _require_scope()
    kind, item_id = str(args.get("kind") or ""), str(args.get("item_id") or "")
    if kind not in ("skills", "workflows"):
        raise _refuse("invalid_arguments", "kind must be 'skills' or 'workflows'.")
    if item_id.startswith(PREFIX) and args.get("enabled", True):
        raise _refuse("learning_evaluation_required", "Learning candidates use the evaluated promotion path.",
                      retryable=False)
    project = get_project_customizations()
    workspace_id = str(args.get("workspace_id") or "")
    try:
        current = project.read(workspace_id, scope, project.item_path(kind, item_id))
    except ProjectError as exc:
        raise _refuse(exc.code, str(exc), retryable=False) from exc
    if current is None:
        raise _refuse("not_found", f"{kind}/{item_id} has not been saved yet; save the draft first.")
    if current["content_hash"] != args.get("expected_content_hash"):
        # The current hash is not revealed: activation must bind content the agent itself saved and verified.
        raise _refuse("edit_conflict", f"{kind}/{item_id} changed since it was saved; save (and verify) it again "
                      "and use the content_hash that save returns.")
    if args.get("enabled", True):
        from app.library.definitions import checksum_files

        files = _activation_files(project, workspace_id, scope, kind, item_id, current)
        report = validate_item(kind, item_id, files)
        if not report.ok:
            raise _refuse("validation_failed", "; ".join(report["errors"][:5]), kind)
        wanted = args.get("configuration_checksum")
        if wanted and wanted != checksum_files(files):
            raise _refuse("activation_content_changed", f"{kind}/{item_id} changed again since that checksum; "
                          "re-read and verify the current files first.",
                          current_files=sorted(files))


PREFLIGHT = {
    "project.skill_draft_save": _preflight_skill,
    "project.workflow_draft_save": _preflight_workflow,
    "project.memory_save": _preflight_memory,
    "project.item_activate": _preflight_activate,
}


def _activation_files(project: Any, workspace_id: str, scope: Any, kind: str, item_id: str,
                      current: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Every file that goes live when this item is activated (the set ``set_item_enabled`` checksums)."""
    if kind == "skills":
        return dict(project.skill_files(workspace_id, scope).get(item_id, {}))
    return {project.item_path(kind, item_id).rsplit("/", 1)[-1]: current["text"]} if current else {}


@_managed_state
def activation_binding(workspace_id: str, scope: Any, kind: str, item_id: str) -> Optional[Dict[str, Any]]:
    """CLOSE-04 F03: the full configuration an activation approval binds (``checksum_files`` of every file)."""
    from app.library.definitions import checksum_files

    try:
        project = get_project_customizations()
        current = project.read(workspace_id, scope, project.item_path(kind, item_id))
        files = _activation_files(project, workspace_id, scope, kind, item_id, current)
    except Exception:  # noqa: BLE001 - no binding means the activation is refused (fail closed)
        return None
    if not files:
        return None
    return {"checksum": checksum_files(files), "files": files}


def activation_preview(workspace_id: str, scope: Any, kind: str, item_id: str) -> Optional[str]:
    """The exact content an activation approval binds, for the approval card (every file, not only SKILL.md)."""
    binding = activation_binding(workspace_id, scope, kind, item_id)
    if binding is None:
        return None
    files = binding["files"]
    order = sorted(files, key=lambda name: (name != "SKILL.md", name))
    if len(order) == 1:
        return files[order[0]]
    return "\n\n".join(f"── {name} ──\n{files[name]}" for name in order)


PREVIEW_FILE_CHARS = 4000
PREVIEW_TOTAL_CHARS = 16000


def activation_preview_snapshot(workspace_id: str, scope: Any, kind: str, item_id: str,
                                bound_checksum: Optional[str]) -> Dict[str, Any]:
    """HF03 WP-C (H11): the activation card's content, taken from one read and checked against the checksum
    the approval binds. Every file is listed (name, size, sha256) even when its text is shortened, every
    omission is stated, and a configuration that no longer matches the bound checksum is shown as changed
    (the activation itself is refused by the same checksum: fail closed)."""
    import hashlib

    from app.library.definitions import checksum_files

    binding = activation_binding(workspace_id, scope, kind, item_id)
    if binding is None:
        return {"status": "unavailable", "manifest": [], "text": "", "truncated": False, "checksum": None}
    files = binding["files"]
    current = checksum_files(files)
    order = sorted(files, key=lambda name: (name != "SKILL.md", name))
    manifest = [{"name": name, "size": len(files[name].encode("utf-8")),
                 "sha256": hashlib.sha256(files[name].encode("utf-8")).hexdigest()} for name in order]
    parts, used, truncated = [], 0, False
    for name in order:
        text = files[name]
        room = max(0, min(PREVIEW_FILE_CHARS, PREVIEW_TOTAL_CHARS - used))
        shown = text[:room]
        used += len(shown)
        note = ""
        if len(shown) < len(text):
            truncated = True
            note = (f"\n… (이 파일은 전체 {len(text)}자 중 {len(shown)}자만 표시 · {len(text) - len(shown)}자 생략 — "
                    "승인은 생략된 부분을 포함한 전체 내용과 해시에 적용됩니다)")
        parts.append(f"── {name} ──\n{shown}{note}")
    # HF03 CLOSE-01 Q11: no bound checksum means activation will be refused (activation_binding_missing),
    # so the card must not read as ready either.
    status = "unbound" if not bound_checksum else ("ok" if bound_checksum == current else "changed")
    return {"status": status, "manifest": manifest, "text": "\n\n".join(parts), "truncated": truncated,
            "checksum": current}


MANAGED_AUTHORING_TOOL_NAMES = (
    "project.memory_save",
    "project.skill_draft_save",
    "project.workflow_draft_save",
    "project.item_activate",
)
