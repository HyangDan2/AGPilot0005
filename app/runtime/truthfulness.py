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

# HF03 WP-C (H07): a dot inside a word (``a.md``) is not a sentence end; QA5 missed every claim naming a file.
_GAP = r"(?:[^\n.。]|\.(?=\S))"
SAVE_CLAIM = re.compile(
    r"(워크스페이스|작업\s*공간|폴더|탐색기)" + _GAP + r"{0,60}?(저장|생성|만들|추가)(되었|됐|했|하였|완료|해\s*두었|해\s*놓았)"
    r"|(저장|생성)(되었|됐|했|하였|완료)" + _GAP + r"{0,40}?(워크스페이스|작업\s*공간|폴더|탐색기)"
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


# HF03 WP-C (H07): a claim that is denied right after the verb ("저장했다고 할 수 없습니다", "저장하지 못했습니다"
# never matches SAVE_CLAIM; "저장했다고 말할 수 없" does) is not a claim.
_NEGATED_AFTER = re.compile(r"^[^\n.。]{0,14}?(다고\s*(할|말할|볼)\s*수\s*없|지\s*않|지\s*못|못\s*했|않았|아닙|실패)")
# a file the claim names: name.ext, or a quoted/backticked name
_NAMED_FILE = re.compile(r"[`'\"“‘]([^`'\"”’\n]{1,120}\.[A-Za-z0-9]{1,8})[`'\"”’]|([A-Za-z0-9_가-힣()\-]+(?:\.[A-Za-z0-9_가-힣()\-]+)*\.(?:md|txt|docx|xlsx|pptx|pdf|csv|json|html|py|ts|zip|hwp|hwpx))(?![A-Za-z0-9])")


def _claims(final_answer: str) -> List[re.Match]:
    return [m for m in SAVE_CLAIM.finditer(final_answer) if not _NEGATED_AFTER.search(final_answer[m.end():m.end() + 24])]


def _claimed_names(final_answer: str, claims: List[re.Match]) -> List[str]:
    """File names in the sentences that carry a save claim (the claim's target)."""
    names: List[str] = []
    for match in claims:
        start = max(final_answer.rfind("\n", 0, match.start()), final_answer.rfind(". ", 0, match.start())) + 1
        ends = [i for i in (final_answer.find("\n", match.end()), final_answer.find(". ", match.end())) if i != -1]
        sentence = final_answer[start:min(ends) if ends else len(final_answer)]
        for named in _NAMED_FILE.finditer(sentence):
            name = (named.group(1) or named.group(2) or "").strip().rsplit("/", 1)[-1].lower()
            if name and name not in names:
                names.append(name)
    return names


def _written_names(item: Dict[str, Any]) -> List[str]:
    result = item["payload"].get("result", item["payload"])
    if not isinstance(result, dict):
        return []
    file = result.get("file") if isinstance(result.get("file"), dict) else {}
    values = [file.get("name"), file.get("path"), result.get("name"), result.get("path"), result.get("target_path")]
    return [str(v).rsplit("/", 1)[-1].lower() for v in values if isinstance(v, str) and v]


def check_save_claim(final_answer: str, messages: Iterable[Any]) -> Optional[Dict[str, Any]]:
    """Return a finding when the answer claims a workspace save that this run did not verify.

    HF03 WP-C (H07): a claim that names files is verified per file against this run's verified writes
    (QA5 accepted any verified write for any claimed target); a negated statement is not a claim.
    """

    if not final_answer:
        return None
    claims = _claims(final_answer)
    if not claims:
        return None
    results = _tool_results(messages)
    verified = [item for item in results if item["name"] in WORKSPACE_WRITES and _verified_write(item)]
    claimed = _claimed_names(final_answer, claims)
    if verified:
        written = {name for item in verified for name in _written_names(item)}
        missing = [name for name in claimed if name not in written]
        # a verified write whose result reports no name may be any of the claimed files: only what
        # exceeds those writes is provably unverified (no false alarm on a save this run did verify)
        unnamed = sum(1 for item in verified if not _written_names(item))
        if len(missing) <= unnamed:
            return None
        notice = "⚠ 확인 결과: 이번 실행에서 다음 파일의 워크스페이스 저장이 확인되지 않았습니다: " + ", ".join(missing)
        return {"code": "unverified_save_claim", "notice": notice, "download_only": False, "unverified_targets": missing}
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
    checks.append({"code": finding["code"], "download_only": finding["download_only"],
                   **({"unverified_targets": finding["unverified_targets"]} if finding.get("unverified_targets") else {})})
    state.claim_checks = checks
    return finding
