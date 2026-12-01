"""WO-INT-03: concurrent writes into the same new folder never surface a UNIQUE violation (QP-16).

The race is made deterministic: the first lookup for the folder misses, and a rival writer
inserts the same folder row just before our insert.
"""

from __future__ import annotations

import pytest

from app.workspace.config import WorkspaceSettings
from app.workspace.contracts import WorkspaceErrorCode
from app.workspace.manager import WorkspaceFailure, WorkspaceManager
from app.workspace.storage import WorkspaceStorage
from app.workspace.store import WorkspaceStore


class Scope:
    owner_id, tenant_id, service_id, authenticated = "owner_a", "default_tenant", "hd2ai-beta", True


class RacingStore:
    def __init__(self, store, folder_name):
        self._store, self._name, self._rival_done = store, folder_name, False

    def __getattr__(self, name):
        return getattr(self._store, name)

    def find_file_by_name(self, workspace_id, parent_id, name):
        if name == self._name and not self._rival_done:
            return None  # the caller now believes the folder is missing
        return self._store.find_file_by_name(workspace_id, parent_id, name)

    def insert_file(self, record):
        if record.get("name") == self._name and record.get("kind") == "folder" and not self._rival_done:
            self._rival_done = True
            self._store.insert_file(dict(record, file_id=record["file_id"] + "x"))  # the rival wins
        return self._store.insert_file(record)


@pytest.fixture()
def manager(tmp_path):
    settings = WorkspaceSettings.for_testing(tmp_path)
    store = WorkspaceStore(settings.resolved_db_path())
    storage = WorkspaceStorage(settings.resolved_storage_root(), max_file_bytes=settings.max_file_bytes)
    return WorkspaceManager(store, storage, settings)


def test_create_directory_reuses_the_rivals_folder(manager):
    workspace = manager.create_workspace(Scope(), "race")
    real = manager.store
    manager.store = RacingStore(real, "shared")

    folder = manager.create_directory(workspace.workspace_id, Scope(), "shared/inner")

    manager.store = real
    shared = real.find_file_by_name(workspace.workspace_id, None, "shared")
    assert shared is not None
    assert real.find_file_by_name(workspace.workspace_id, shared["file_id"], "inner")["file_id"] == folder.file_id


def test_create_folder_reports_file_exists_not_a_500(manager):
    workspace = manager.create_workspace(Scope(), "race2")
    manager.store = RacingStore(manager.store, "shared")
    with pytest.raises(WorkspaceFailure) as caught:
        manager.create_folder(workspace.workspace_id, Scope(), "shared")
    assert caught.value.error.code is WorkspaceErrorCode.FILE_EXISTS
