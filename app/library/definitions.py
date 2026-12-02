"""WO-R33: validation of customisation documents (Library and project ``.agcore``).

Every kind is validated the same way whether it comes from Git, the production overlay, an
import bundle or a project folder, and the same validator runs before an edit is saved, before
it is approved and before the runtime registers it.  A failed validation never reaches the
runtime.

Kinds and their files
---------------------
* ``skills``    — ``SKILL.md`` (+ ``references/*.md``)
* ``rules``     — one ``.json`` or ``.md`` rule document
* ``hooks``     — ``{"hooks": [{hook_id, events, handler, failure_policy, ...}]}``; ``handler`` is a
  trusted handler id, never code
* ``workflows`` — ``agcore.workflow/1`` definitions (see :mod:`app.library.workflows`)
* ``tools``     — catalogue metadata (JSON object)
* ``mcp``       — ``{"servers": [...]}`` approved connection definitions without credentials
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List, Mapping, Optional

from app.library.hook_handlers import TRUSTED_HANDLERS
from app.library.secret_scan import find_secrets

__all__ = ["KINDS", "MAIN_FILE", "ValidationReport", "validate_item", "checksum_files"]

KINDS = ("skills", "rules", "hooks", "workflows", "tools", "mcp")

#: The file that holds an item's definition (skills keep references next to it).
MAIN_FILE = {"skills": "SKILL.md", "rules": None, "hooks": None, "workflows": None, "tools": None, "mcp": None}

_FORBIDDEN_HOOK_FIELDS = ("command", "shell", "script", "python", "exec", "code", "allow_shell", "module", "callable")
_MAX_FILE_BYTES = 256 * 1024


class ValidationReport(dict):
    @property
    def ok(self) -> bool:
        return not self.get("errors")


def checksum_files(files: Mapping[str, str]) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("utf-8") + b"\0" + files[name].encode("utf-8") + b"\0")
    return "sha256:" + digest.hexdigest()


def _json(text: str, errors: List[str]) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        errors.append(f"invalid_json: line {exc.lineno} {exc.msg}")
        return None


def validate_item(
    kind: str,
    item_id: str,
    files: Mapping[str, str],
    *,
    known_capabilities: Optional[Iterable[str]] = None,
) -> ValidationReport:
    errors: List[str] = []
    warnings: List[str] = []
    info: Dict[str, Any] = {}
    if kind not in KINDS:
        return ValidationReport(errors=[f"unknown_kind: {kind}"], warnings=[], info={})
    if not files:
        return ValidationReport(errors=["no_files"], warnings=[], info={})
    for name, text in files.items():
        if not isinstance(text, str):
            errors.append(f"file_not_text: {name}")
            continue
        if len(text.encode("utf-8")) > _MAX_FILE_BYTES:
            errors.append(f"file_too_large: {name}")
        normalized = name.replace("\\", "/")
        if normalized.startswith("/") or ".." in normalized.split("/"):
            errors.append(f"invalid_file_name: {name}")
        for finding in find_secrets(text):
            errors.append(f"credential_not_allowed: {name}: {finding}")
    if errors:
        return ValidationReport(errors=errors, warnings=warnings, info=info)

    if kind == "skills":
        from app.workflow.skills import SkillError, parse_skill_markdown

        text = files.get("SKILL.md")
        if text is None:
            errors.append("missing_file: SKILL.md")
        elif _yaml_error(text):
            errors.append(f"invalid_frontmatter_yaml: {_yaml_error(text)} (quote values that contain ': ')")
        else:
            try:
                package = parse_skill_markdown(text, source=f"{item_id}/SKILL.md")
            except (SkillError, ValueError) as exc:
                errors.append(f"invalid_skill: {exc}")
            else:
                manifest = package.manifest
                info.update(name=manifest.name, version=manifest.version,
                            required_capabilities=list(manifest.required_capabilities))
                if manifest.name != item_id:
                    errors.append(f"skill_name_mismatch: {manifest.name} != {item_id}")
                for ref in manifest.references:
                    if ref not in files and f"references/{ref}" not in files:
                        errors.append(f"missing_reference: {ref}")
                _check_capabilities(manifest.required_capabilities, known_capabilities, warnings, errors)
    elif kind == "rules":
        from app.workflow.rules import RuleLayer, RuleLoadError, parse_rule_document

        name, text = next(iter(files.items()))
        fmt = "md" if name.lower().endswith(".md") else "json"
        try:
            rules = parse_rule_document(text, layer=RuleLayer.PRODUCT, source=name, fmt=fmt)
        except (RuleLoadError, ValueError) as exc:
            errors.append(f"invalid_rules: {exc}")
        else:
            if not rules:
                warnings.append("no_rules")
            info["rules"] = [{"key": rule.key, "category": rule.category} for rule in rules]
    elif kind == "hooks":
        payload = _json(next(iter(files.values())), errors)
        if payload is not None:
            _validate_hooks(payload, errors, info)
    elif kind == "workflows":
        from app.library.workflows import validate_workflow

        payload = _json(next(iter(files.values())), errors)
        if payload is not None:
            result = validate_workflow(payload, known_capabilities=known_capabilities)
            errors.extend(result["errors"])
            warnings.extend(result["warnings"])
            if isinstance(payload, Mapping):
                if payload.get("id") != item_id:
                    errors.append(f"workflow_id_mismatch: {payload.get('id')} != {item_id}")
                info.update(version=payload.get("version"), required_capabilities=result.get("capabilities", []))
    elif kind == "mcp":
        payload = _json(next(iter(files.values())), errors)
        if payload is not None:
            _validate_mcp(payload, errors, warnings, info)
    elif kind == "tools":
        payload = _json(next(iter(files.values())), errors)
        if payload is not None and not isinstance(payload, Mapping):
            errors.append("tools_metadata_must_be_object")
    return ValidationReport(errors=errors, warnings=warnings, info=info)


def _yaml_error(text: str) -> str:
    """The YAML error of a SKILL.md front matter ('' when valid or when PyYAML is absent).

    The engine's parser silently falls back to a minimal reader on invalid YAML; an editor
    must instead be told, or a value like ``a: b: c`` drops every field after it.
    """
    try:
        import yaml  # type: ignore
    except ImportError:
        return ""
    parts = text.split("---", 2)
    if len(parts) < 3:
        return ""
    try:
        yaml.safe_load(parts[1])
    except yaml.YAMLError as exc:  # type: ignore[attr-defined]
        return str(getattr(exc, "problem", "") or "yaml_error")
    return ""


_CAPABILITY_NAME = __import__("re").compile(r"^[A-Za-z][A-Za-z0-9_\-]*(\.[A-Za-z0-9_\-]+)*$")


def _check_capabilities(required: Iterable[str], known: Optional[Iterable[str]], warnings: List[str],
                        errors: Optional[List[str]] = None) -> None:
    for capability in required:
        if errors is not None and (len(capability) > 128 or not _CAPABILITY_NAME.match(capability)):
            errors.append(f"invalid_capability_name: {capability[:60]}")
    if known is None:
        return
    known_set = set(known)
    for capability in required:
        if capability not in known_set:
            warnings.append(f"capability_not_in_registry: {capability}")


def _validate_hooks(payload: Any, errors: List[str], info: Dict[str, Any]) -> None:
    from app.workflow.hooks import HookEvent

    if not isinstance(payload, Mapping) or not isinstance(payload.get("hooks"), list):
        errors.append("hooks_document_must_have_hooks_list")
        return
    seen = set()
    hooks_info = []
    for index, hook in enumerate(payload["hooks"]):
        if not isinstance(hook, Mapping):
            errors.append(f"hook[{index}]_not_object")
            continue
        hook_id = str(hook.get("hook_id") or "")
        if not hook_id or len(hook_id) > 128:
            errors.append(f"hook[{index}]_invalid_hook_id")
        if hook_id in seen:
            errors.append(f"duplicate_hook_id: {hook_id}")
        seen.add(hook_id)
        for field in _FORBIDDEN_HOOK_FIELDS:
            if field in hook:
                errors.append(f"hook_code_not_allowed: {hook_id}: {field}")
        handler = str(hook.get("handler") or "")
        if handler not in TRUSTED_HANDLERS:
            errors.append(f"untrusted_hook_handler: {hook_id}: {handler or '-'}")
        events = hook.get("events") or ([hook["event"]] if hook.get("event") else [])
        if not events:
            errors.append(f"hook_without_event: {hook_id}")
        for event in events:
            try:
                HookEvent(str(event))
            except ValueError:
                errors.append(f"unknown_hook_event: {hook_id}: {event}")
        if str(hook.get("failure_policy") or "fail_open") not in ("fail_open", "fail_closed"):
            errors.append(f"invalid_failure_policy: {hook_id}")
        if hook.get("required_permission") not in (None, "read", "write", "admin"):
            errors.append(f"invalid_required_permission: {hook_id}")
        timeout = hook.get("timeout_seconds", 5)
        if not isinstance(timeout, (int, float)) or not (0 < float(timeout) <= 120):
            errors.append(f"invalid_hook_timeout: {hook_id}")
        hooks_info.append({"hook_id": hook_id, "events": list(events), "handler": handler,
                           "protected": bool(hook.get("protected"))})
    info["hooks"] = hooks_info


def _validate_mcp(payload: Any, errors: List[str], warnings: List[str], info: Dict[str, Any]) -> None:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("servers"), list):
        errors.append("mcp_document_must_have_servers_list")
        return
    ids = []
    for index, server in enumerate(payload["servers"]):
        if not isinstance(server, Mapping):
            errors.append(f"server[{index}]_not_object")
            continue
        server_id = str(server.get("server_id") or server.get("id") or "")
        if not server_id:
            errors.append(f"server[{index}]_missing_server_id")
        transport = str(server.get("transport") or "")
        if transport not in ("http", "stdio"):
            errors.append(f"invalid_transport: {server_id}: {transport or '-'}")
        if transport == "http":
            endpoint = str(server.get("endpoint") or server.get("url") or "")
            if not endpoint.startswith(("https://", "http://127.0.0.1", "http://localhost")):
                errors.append(f"http_mcp_requires_https_or_loopback: {server_id}")
        if transport == "stdio":
            warnings.append(f"stdio_mcp_fail_closed_on_windows: {server_id}")
        for key in ("headers", "env"):
            block = server.get(key)
            if isinstance(block, Mapping):
                for name, value in block.items():
                    if isinstance(value, str) and value and not value.startswith("$") and any(
                        token in name.lower() for token in ("auth", "token", "key", "secret", "password")
                    ):
                        errors.append(f"credential_not_allowed: {server_id}: {key}.{name}")
        ids.append(server_id)
    info["servers"] = ids
