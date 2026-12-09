"""WO-R3.1 WO-03: execution truthfulness, checked by the runtime (not by prompt wording).

A tool call that succeeded is not the same as the user's request having succeeded. The check runs
once, after the final answer, against what the tools actually returned in this run:

* a claim that a file was saved/created in the workspace needs a verified workspace write in this
  run (``saved: true`` from the office lifecycle, or a successful create/patch/move result);
* otherwise the run is reported ``partial`` with ``unverified_save_claim`` and the answer gets a
  visible correction -- including the case seen in production UAT where only a 24h download link
  had been produced.

The check is deliberately narrow (save claims only): it must never rewrite a correct answer.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional

SAVE_CLAIM = re.compile(
    r"(워크스페이스|작업\s*공간|폴더|탐색기)[^\n.。]{0,40}?(저장|생성|만들|추가)(되었|됐|했|하였|완료|해\s*두었|해\s*놓았)"
    r"|(저장|생성)(되었|됐|했|하였|완료)[^\n.。]{0,30}?(워크스페이스|작업\s*공간|폴더|탐색기)"
    r"|\bsaved\s+(it\s+)?(to|in|into)\s+(the\s+)?(workspace|folder)",
    re.IGNORECASE,
)
WORKSPACE_WRITES = {
    "workspace_create_document", "workspace_update_document", "workspace_create_file",
    "workspace_patch_file", "workspace_move_file", "canvas.save_to_workspace",
}
DOWNLOAD_ONLY = {"docx.from_markdown"}


def _capability_name(name: Any) -> Any:
    """Tool messages carry the qualified name; the write set is keyed by capability (INT02 / HF02-B1).

    ``workspace.<op>`` (HF02) and ``builtin.workspace_<op>`` (pre-HF02) both mean ``workspace_<op>``.
    """
    if not isinstance(name, str):
        return name
    if name.startswith("workspace."):
        return "workspace_" + name[len("workspace."):]
    if name.startswith("builtin.workspace_"):
        return name[len("builtin."):]
    return name


def _tool_results(messages: Iterable[Any]) -> List[Dict[str, Any]]:
    out = []
    for message in messages or ():
        if getattr(message, "role", None) != "tool":
            continue
        try:
            payload = json.loads(getattr(message, "content", "") or "")
        except (TypeError, ValueError):
            payload = None
        out.append({"name": _capability_name(getattr(message, "name", None)), "payload": payload if isinstance(payload, dict) else {}})
    return out


def _verified_write(item: Dict[str, Any]) -> bool:
    payload = item["payload"]
    if payload.get("status") not in (None, "ok") or payload.get("error"):
        return False
    result = payload.get("result", payload)
    if not isinstance(result, dict):
        return False
    if item["name"] in ("workspace_create_document", "workspace_update_document"):
        return result.get("saved") is True
    return bool((result.get("file") or {}).get("file_id") or result.get("file_id") or result.get("revision"))


def check_save_claim(final_answer: str, messages: Iterable[Any]) -> Optional[Dict[str, Any]]:
    """Return a finding when the answer claims a workspace save that this run did not verify."""

    if not final_answer or not SAVE_CLAIM.search(final_answer):
        return None
    results = _tool_results(messages)
    if any(item["name"] in WORKSPACE_WRITES and _verified_write(item) for item in results):
        return None
    download_only = any(item["name"] in DOWNLOAD_ONLY and not item["payload"].get("error") for item in results)
    notice = "⚠ 확인 결과: 이번 실행에서 워크스페이스 저장이 확인되지 않았습니다."
    if download_only:
        notice += " 생성된 파일은 다운로드 링크로만 제공되며 워크스페이스에는 없습니다."
    return {"code": "unverified_save_claim", "notice": notice, "download_only": download_only}


def apply(state) -> Optional[Dict[str, Any]]:
    """Run the checks on a finished run; mutate the answer/status and return the finding."""

    finding = check_save_claim(state.final_answer or "", state.messages)
    if finding is None:
        return None
    state.final_answer = (state.final_answer or "").rstrip() + "\n\n" + finding["notice"]
    if state.status == "completed":
        state.status = "partial"
    checks = list(getattr(state, "claim_checks", None) or [])
    checks.append({"code": finding["code"], "download_only": finding["download_only"]})
    state.claim_checks = checks
    return finding
