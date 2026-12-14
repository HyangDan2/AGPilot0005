"""Revision pins of one run (WO-B01-S02 U2.2, Contract Lock §5).

A run fixes, at reference resolution, the revision and content hash of every Workspace file it
may read: the client's ``reference_pins`` where given, otherwise the revision the inventory saw.
The map travels in a context variable, the same pattern as ``current_run_workspace_binding``.

* ``WorkspaceManager.read_file`` is the single byte-read choke point: a pinned file whose
  current revision moved is ``revision_conflict``; bytes whose hash differs from the pin (an
  external folder edit not yet synced) are ``content_conflict``. Newer bytes are never returned
  under an older pin, and the reader never silently reads the newer revision.
* Retrieval drops chunks of any other revision of a pinned file and reports them as stale.
"""

from __future__ import annotations

import hashlib
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional

from app.workspace.contracts import WorkspaceErrorCode


@dataclass(frozen=True)
class Pin:
    revision: int
    content_hash: str = ""
    origin: str = "resolution"  # "client" when the request pinned it

    def as_dict(self) -> Dict[str, Any]:
        return {"revision": self.revision, "content_hash": self.content_hash, "origin": self.origin}


current_run_reference_pins: ContextVar[Optional[Mapping[str, Pin]]] = ContextVar(
    "current_run_reference_pins", default=None,
)


current_delegated_files: ContextVar[Optional[frozenset[str]]] = ContextVar(
    "current_delegated_files", default=None,
)


def permits_file(file_id: str) -> bool:
    selected = current_delegated_files.get()
    return selected is None or file_id in selected


def pin_for(file_id: str) -> Optional[Pin]:
    pins = current_run_reference_pins.get()
    return pins.get(file_id) if pins else None


def check_read(file_id: str, requested_revision: Optional[int], current_revision: int) -> Optional[Pin]:
    """Before reading: refuse a pinned file whose revision moved, or a request for another revision."""
    from app.workspace.manager import WorkspaceFailure

    if not permits_file(file_id):
        raise WorkspaceFailure(WorkspaceErrorCode.FILE_NOT_FOUND, "File is outside the delegated scope.")
    pin = pin_for(file_id)
    if pin is None:
        return None
    if requested_revision is not None and int(requested_revision) != pin.revision:
        raise WorkspaceFailure(
            WorkspaceErrorCode.REVISION_CONFLICT, "this run is pinned to another revision of the file",
            file_id=file_id, expected_revision=pin.revision, requested_revision=int(requested_revision),
        )
    if current_revision != pin.revision:
        raise WorkspaceFailure(
            WorkspaceErrorCode.REVISION_CONFLICT, "the file changed after this run fixed its revision",
            file_id=file_id, expected_revision=pin.revision, current_revision=current_revision,
        )
    return pin


def check_bytes(file_id: str, pin: Optional[Pin], revision: int, data: bytes) -> None:
    """After reading: the bytes must be exactly the pinned revision's bytes."""
    from app.workspace.manager import WorkspaceFailure

    if pin is None:
        return
    if revision != pin.revision:
        raise WorkspaceFailure(
            WorkspaceErrorCode.REVISION_CONFLICT, file_id=file_id,
            expected_revision=pin.revision, current_revision=revision,
        )
    if pin.content_hash:
        actual = "sha256:" + hashlib.sha256(data).hexdigest()
        if actual != pin.content_hash:
            raise WorkspaceFailure(
                WorkspaceErrorCode.CONTENT_CONFLICT, "the file's bytes changed outside the workspace during this run",
                file_id=file_id, revision=revision, expected_hash=pin.content_hash, actual_hash=actual,
            )


def chunk_is_stale(file_id: str, chunk_revision: int, sink: Optional[List[Dict[str, Any]]] = None) -> bool:
    """A chunk of a pinned file from another revision is dropped (and reported), never cited."""
    if not permits_file(file_id):
        return True
    pin = pin_for(file_id)
    if pin is None or int(chunk_revision) == pin.revision:
        return False
    if sink is not None:
        sink.append({"file_id": file_id, "chunk_revision": int(chunk_revision), "pinned_revision": pin.revision})
    return True


def build_pins(inventory: Iterable[Any], client_pins: Mapping[str, int]) -> Dict[str, Pin]:
    """Pins for every Workspace file of the inventory. A client pin must equal what was resolved."""
    pins: Dict[str, Pin] = {}
    for reference in inventory:
        file_id = getattr(reference, "document_id", None)
        if not file_id:
            continue
        revision = int(getattr(reference, "revision", 0) or 0)
        content_hash = str((getattr(reference, "metadata", None) or {}).get("content_hash") or "")
        pins[file_id] = Pin(revision, content_hash, "client" if file_id in client_pins else "resolution")
    return pins
