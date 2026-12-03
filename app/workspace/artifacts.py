"""WO-R3.1 WO-04: Office artifact lifecycle into the workspace.

Production UAT (2026-12-01): a DOCX report was generated and offered as a 24h download, while the
model said it had been "saved to the workspace". Nothing was saved.

Lifecycle (DOCX, XLSX and PPTX share it):

    generate (AGTools engine) -> validate (re-parse the bytes) -> save (atomic workspace write,
    explicit overwrite, revision conflict) -> verify (re-read; content hash must match) ->
    register/index (the normal upload path queues indexing) -> result

Success is returned only after the re-read matches. Every failure says what did and did not
happen (``saved: false``), temporary engine documents are deleted, and an edit never touches the
original revision: the workspace keeps it as the previous revision.
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional

from app.workspace.contracts import (
    FileKind,
    InvalidRelativePath,
    WorkspaceErrorCode,
    WorkspaceWriteRequest,
    validate_relative_path,
)
from app.workspace.manager import WorkspaceFailure

OFFICE_MIME = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


import re

# A reader's display of a spreadsheet formula ("=B2/C2 -> 1.2", "=B2/C2 -> ∅"): content copied from
# a read, not data. Rebuilding an existing workbook from it loses formulas, types and sheet names.
_READ_DISPLAY = re.compile(r"^=.+\s->\s")
_NUMBER = re.compile(r"^-?(0|[1-9]\d*)(\.\d+)?$")


def _cell(value):
    """Spreadsheet numbers stay numbers ("120" -> 120); codes like "007" stay text."""
    if isinstance(value, str) and _NUMBER.match(value.strip()):
        text = value.strip()
        return float(text) if "." in text else int(text)
    return value


def _normalize_operation(op: Dict[str, Any]) -> Dict[str, Any]:
    """Accept {"kind": ...} for {"op": ...}: blocks use "kind", and a live model carried that over
    to edit operations (R31-05), so every edit failed on a field name."""
    if not isinstance(op, dict):
        return op
    if "op" not in op and "kind" in op:
        op = {**{k: v for k, v in op.items() if k != "kind"}, "op": op["kind"]}
    if "sheet" not in op and isinstance(op.get("cell"), str) and "!" in op["cell"]:
        sheet, cell = op["cell"].rsplit("!", 1)  # "분기매출!C5"
        op = {**op, "sheet": sheet.strip("'"), "cell": cell}
    return op


class ArtifactError(Exception):
    def __init__(self, code: str, message: str, **context: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.context = code, message, context


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def office_mime(path: str) -> str:
    ext = PurePosixPath(path).suffix.lower()
    if ext not in OFFICE_MIME:
        raise ArtifactError("unsupported_format", "only .docx, .xlsx and .pptx documents can be generated", path=path)
    return OFFICE_MIME[ext]


class ArtifactLifecycle:
    def __init__(self, manager, engine, *, find_rel, download_url) -> None:
        self.manager = manager
        self.engine = engine            # AgtoolsProvider (create_as / update_as / upload / download / delete)
        self._find_rel = find_rel       # (workspace_id, scope, rel) -> FileIdentity | None
        self._download_url = download_url  # (workspace_id, file_id, revision) -> str

    # ------------------------------------------------------------------ public
    def create(self, workspace_id: str, scope, *, path: str, blocks: List[Dict[str, Any]],
               sheet_name: Optional[str] = None, overwrite: bool = False,
               confirm_overwrite: bool = False) -> Dict[str, Any]:
        staged = self.prepare_create(workspace_id, scope, path=path, blocks=blocks, sheet_name=sheet_name,
                                     overwrite=overwrite, confirm_overwrite=confirm_overwrite)
        return self.commit_candidate(workspace_id, scope, staged)

    def prepare_create(self, workspace_id: str, scope, *, path: str, blocks: List[Dict[str, Any]],
                       sheet_name: Optional[str] = None, overwrite: bool = False,
                       confirm_overwrite: bool = False):
        rel = self._rel(path)
        mime = office_mime(rel)
        for block in blocks:
            for row in block.get("rows") or []:
                if any(isinstance(v, str) and _READ_DISPLAY.match(v) for v in row):
                    raise ArtifactError(
                        "use_update_document",
                        "these cells are a read display of formulas; to change an existing workbook use "
                        "workspace_update_document (output_path keeps the original)",
                        path=rel,
                    )
        if rel.lower().endswith(".xlsx"):
            blocks = [{**b, "rows": [[_cell(v) for v in row] for row in b.get("rows") or []]} for b in blocks]
        existing = self._find_rel(workspace_id, scope, rel)
        self._guard_target(existing, rel, overwrite, confirm_overwrite)
        tenant, owner = self._identity(scope)
        doc_id = None
        template_id = None
        try:
            payload = {"name": PurePosixPath(rel).name, "mime_type": mime, "blocks": blocks,
                       "metadata": {"sheet_name": str(sheet_name)[:31]} if sheet_name and rel.lower().endswith(".xlsx") else {}}
            # WP-12: the user's template example for this format (if applied to the run) keeps its
            # Office styles, theme and layouts; the engine checks the caller owns that document.
            from app.knowledge.document_examples import template_for

            template_id = template_for(rel)
            if template_id:
                payload["template_document_id"] = template_id
                payload["template_mode"] = "styles"  # the example's look, never its content
            created = self.engine.create_as(payload, tenant=tenant, owner=owner)
            doc_id = created["document"]["document_id"]
            data = self.engine.download(doc_id, tenant=tenant, owner=owner)
            warnings = list(created.get("warnings") or [])
        finally:
            self._cleanup(doc_id, tenant, owner)
        extra = {"operation": "create", "engine_warnings": warnings}
        if template_id:
            extra["template_document_id"] = template_id
        return rel, mime, data, existing, extra

    def commit_candidate(self, workspace_id: str, scope, staged, *, verification=None):
        rel, mime, data, existing, extra = staged
        if verification is not None:
            extra = {**extra, "verification": verification}
        return self._save(workspace_id, scope, rel, mime, data, existing=existing, overwrite=bool(existing), extra=extra)

    def update(self, workspace_id: str, scope, *, file_id: Optional[str], path: Optional[str],
               operations: List[Dict[str, Any]], expected_revision: Optional[int] = None,
               output_path: Optional[str] = None, overwrite: bool = False,
               confirm_overwrite: bool = False) -> Dict[str, Any]:
        staged = self.prepare_update(
            workspace_id, scope, file_id=file_id, path=path, operations=operations,
            expected_revision=expected_revision, output_path=output_path,
            overwrite=overwrite, confirm_overwrite=confirm_overwrite,
        )
        return self.commit_candidate(workspace_id, scope, staged)

    def prepare_update(self, workspace_id: str, scope, *, file_id: Optional[str], path: Optional[str],
                       operations: List[Dict[str, Any]], expected_revision: Optional[int] = None,
                       output_path: Optional[str] = None, overwrite: bool = False,
                       confirm_overwrite: bool = False):
        identity = self._resolve(workspace_id, scope, file_id, path)
        rel_source = self._rel(getattr(identity, "relative_path", None) or identity.path)
        mime = office_mime(rel_source)
        if expected_revision is not None and int(expected_revision) != int(identity.revision):
            raise ArtifactError("revision_conflict", "the file changed since it was read",
                                expected_revision=expected_revision, current_revision=identity.revision)
        source_bytes = self.manager.read_revision_bytes(
            self.manager.store.get_workspace(workspace_id),
            self.manager.store.get_file(workspace_id, identity.file_id), identity.revision,
        )[0]
        if _sha256(source_bytes) != identity.content_hash:
            raise ArtifactError("revision_conflict", "the file changed while it was being read",
                                current_revision=identity.revision)

        target_rel = self._rel(output_path) if output_path else rel_source
        if target_rel != rel_source:
            if office_mime(target_rel) != mime:
                raise ArtifactError("unsupported_format", "an edit keeps the document format", path=target_rel)
            target = self._find_rel(workspace_id, scope, target_rel)
            self._guard_target(target, target_rel, overwrite, confirm_overwrite)
        else:
            # In place: a zero-copy folder has no older revision on disk, so this needs the same
            # approval as any overwrite; without it the caller writes to output_path instead.
            target = identity
            self._guard_target(target, target_rel, overwrite, confirm_overwrite)

        tenant, owner = self._identity(scope)
        doc_id = None
        try:
            uploaded = self.engine.upload(PurePosixPath(rel_source).name, mime, source_bytes, tenant=tenant, owner=owner)
            doc_id = uploaded["document"]["document_id"]
            revision = int(uploaded["document"].get("revision") or 0)
            response = self.engine.update_as(
                doc_id, {"document_id": doc_id, "expected_revision": revision,
                         "operations": [_normalize_operation(op) for op in operations]},
                tenant=tenant, owner=owner,
            )
            skipped = list(response.get("skipped") or [])
            if not response.get("applied"):
                raise ArtifactError("no_change_applied", "none of the requested changes could be applied",
                                    skipped=skipped, warnings=response.get("warnings") or [])
            data = self.engine.download(doc_id, tenant=tenant, owner=owner)
        finally:
            self._cleanup(doc_id, tenant, owner)
        extra = {
            "operation": "update",
            "source": {"file_id": identity.file_id, "revision": identity.revision, "content_hash": identity.content_hash},
            "applied": list(response.get("applied") or []),
            "skipped": skipped,
            "engine_warnings": list(response.get("warnings") or []),
            "diff_summary": response.get("diff_summary") or "",
        }
        return target_rel, mime, data, target, extra

    # ------------------------------------------------------------------ steps
    def _save(self, workspace_id, scope, rel, mime, data: bytes, *, existing, overwrite: bool,
              extra: Dict[str, Any]) -> Dict[str, Any]:
        if not data:
            raise ArtifactError("generation_failed", "the document engine returned an empty file")
        self._validate(rel, mime, data)
        request = WorkspaceWriteRequest(
            path=rel, content_base64=base64.b64encode(data).decode("ascii"), mime_type=mime,
            expected_content_hash=existing.content_hash if existing is not None else None,
            create_parents=True, overwrite=overwrite,
        )
        result = self.manager.write_file(workspace_id, scope, request)
        payload = result.model_dump(mode="json")
        file_info = payload.get("file") or {}
        file_id = file_info.get("file_id")
        if payload.get("client_write") or not file_id:
            # A browser-local workspace is written by the client; the server cannot confirm it.
            return {"saved": False, "pending_client_write": True, "path": rel, "mime_type": mime,
                    "size_bytes": len(data), "content_hash": _sha256(data), **extra,
                    "note": "the browser must write this file; it is not saved until it reports back"}
        verify = self._verify(workspace_id, scope, file_id, _sha256(data))
        return {
            "saved": True,
            "artifact_id": f"{file_id}@{verify['revision']}",
            "file_id": file_id,
            "path": rel,
            "name": PurePosixPath(rel).name,
            "mime_type": mime,
            "size_bytes": len(data),
            "content_hash": verify["content_hash"],
            "revision": verify["revision"],
            "previous_revision": existing.revision if existing is not None else None,
            "download_url": self._download_url(workspace_id, file_id, verify["revision"]),
            "index_status": verify["index_status"],
            "verified": "re-read from the workspace; content hash matches",
            **extra,
        }

    def _validate(self, rel: str, mime: str, data: bytes) -> None:
        """The bytes must open as the declared format before anything is written."""

        if data[:2] != b"PK":
            raise ArtifactError("invalid_document", "the generated file is not an Office package", path=rel)
        try:
            from app.knowledge.contracts import ReadMode, ReadRequest

            self.engine.read_inline(
                name=PurePosixPath(rel).name, mime_type=mime, data=data,
                request=ReadRequest(document_id="artifact-validate", mode=ReadMode.OUTLINE, max_chars=2000),
            )
        except Exception as exc:  # parse failure: the file would not open
            raise ArtifactError("invalid_document", f"the generated file does not parse ({type(exc).__name__})", path=rel) from exc

    def _verify(self, workspace_id, scope, file_id: str, expected_hash: str) -> Dict[str, Any]:
        identity = self.manager.get_file_metadata(workspace_id, file_id, scope)
        record = self.manager.store.get_file(workspace_id, file_id)
        stored, actual = self.manager.read_revision_bytes(
            self.manager.store.get_workspace(workspace_id), record, identity.revision
        )
        if actual != expected_hash or _sha256(stored) != expected_hash:
            raise ArtifactError("save_not_verified", "the stored file does not match what was generated",
                                file_id=file_id, revision=identity.revision)
        return {"revision": identity.revision, "content_hash": actual,
                "index_status": getattr(identity.index_status, "value", identity.index_status)}

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _rel(path: Optional[str]) -> str:
        if not path:
            raise ArtifactError("invalid_request", "path is required")
        try:
            return validate_relative_path(str(path).lstrip("/"))
        except InvalidRelativePath as exc:
            raise ArtifactError("invalid_path", str(exc), path=path) from exc

    @staticmethod
    def _guard_target(existing, rel: str, overwrite: bool, confirm_overwrite: bool) -> None:
        if existing is None:
            return
        if existing.kind is FileKind.FOLDER:
            raise WorkspaceFailure(WorkspaceErrorCode.INVALID_PATH, path=rel, reason="is_a_folder")
        if not (overwrite and confirm_overwrite):
            raise WorkspaceFailure(
                WorkspaceErrorCode.APPROVAL_REQUIRED, path=rel, file_id=existing.file_id,
                current_revision=existing.revision, action="overwrite", required=["overwrite", "confirm_overwrite"],
            )

    def _resolve(self, workspace_id, scope, file_id, path):
        if file_id:
            return self.manager.get_file_metadata(workspace_id, file_id, scope)
        identity = self._find_rel(workspace_id, scope, self._rel(path))
        if identity is None:
            raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, path=path)
        return identity

    @staticmethod
    def _identity(scope):
        return getattr(scope, "tenant_id", None), getattr(scope, "owner_id", None)

    def _cleanup(self, doc_id, tenant, owner) -> None:
        if not doc_id:
            return
        try:
            self.engine.delete(doc_id, tenant=tenant, owner=owner)
        except Exception:  # best effort: the engine copy is temporary either way
            pass
