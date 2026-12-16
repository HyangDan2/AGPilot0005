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
    arguments: Dict[str, Dict[str, Any]] = {}  # HF03 CLOSE-01 F05: the call that produced each result
    for message in messages or ():
        if getattr(message, "role", None) == "assistant":
            for call in getattr(message, "tool_calls", None) or ():
                try:
                    args = json.loads(getattr(getattr(call, "function", None), "arguments", None) or "{}")
                except (TypeError, ValueError):
                    args = {}
                arguments[str(getattr(call, "id", ""))] = args if isinstance(args, dict) else {}
            continue
        if getattr(message, "role", None) != "tool":
            continue
        try:
            payload = json.loads(getattr(message, "content", "") or "")
        except (TypeError, ValueError):
            payload = None
        out.append({"name": _capability_name(getattr(message, "name", None)), "payload": payload if isinstance(payload, dict) else {},
                    "arguments": arguments.get(str(getattr(message, "tool_call_id", "") or ""), {})})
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
# a file the claim names: [folder/]name.ext, or a quoted/backticked name (HF03 CLOSE-01 F05: the folder is kept)
_NAMED_FILE = re.compile(r"[`'\"“‘]([^`'\"”’\n]{1,160}\.[A-Za-z0-9]{1,8})[`'\"”’]|((?:[A-Za-z0-9_가-힣()\-.]+[/\\])*[A-Za-z0-9_가-힣()\-]+(?:\.[A-Za-z0-9_가-힣()\-]+)*\.(?:md|txt|docx|xlsx|pptx|pdf|csv|json|html|py|ts|zip|hwp|hwpx))(?![A-Za-z0-9])")


def _norm_path(value: Any) -> str:
    """A Workspace-relative path in one spelling: '/' separators, no leading './' or '/', case-folded."""
    path = str(value or "").strip().replace("\\", "/")
    path = re.sub(r"/{2,}", "/", path)
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/").casefold()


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
            name = _norm_path(named.group(1) or named.group(2) or "")
            if name and name not in names:
                names.append(name)
    return names


def _write_identity(item: Dict[str, Any]) -> Dict[str, set]:
    """HF03 CLOSE-01 F05: what a verified write is known to have written.

    ``paths``: Workspace-relative paths from the result (file.path, path, target_path) or, failing that, the
    path arguments of the call that produced it; ``names``: file names known without a folder.
    """
    result = item["payload"].get("result", item["payload"])
    result = result if isinstance(result, dict) else {}
    file = result.get("file") if isinstance(result.get("file"), dict) else {}
    paths = {_norm_path(v) for v in (file.get("path"), result.get("path"), result.get("target_path")) if isinstance(v, str) and v.strip()}
    if not paths:
        args = item.get("arguments") or {}
        paths = {_norm_path(v) for v in (args.get("path"), args.get("file_path"), args.get("target_path")) if isinstance(v, str) and v.strip()}
    names = {_norm_path(v).rsplit("/", 1)[-1] for v in (file.get("name"), result.get("name")) if isinstance(v, str) and v.strip()}
    names |= {p.rsplit("/", 1)[-1] for p in paths}
    return {"paths": paths, "names": names}


def _written_names(item: Dict[str, Any]) -> List[str]:
    return sorted(_write_identity(item)["names"])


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
        # HF03 CLOSE-01 F05: compare Workspace-relative paths, not bare names. A claim with a folder needs a
        # write to that exact path; a bare name needs a write of that file name. A write known only by its
        # name cannot confirm a claim about a folder ("unconfirmable"), and a write to another path never
        # counts. A write whose result and call name nothing may stand for one claimed file each (QA1 rule);
        # beyond that the claims are unconfirmable, not verified.
        identities = [_write_identity(item) for item in verified]
        unknown = sum(1 for ident in identities if not ident["paths"] and not ident["names"])
        missing: List[str] = []
        unconfirmable: List[str] = []
        for claim in claimed:
            base = claim.rsplit("/", 1)[-1]
            if "/" in claim:
                if any(claim in ident["paths"] for ident in identities):
                    continue
                if any(base in ident["names"] and not ident["paths"] for ident in identities):
                    unconfirmable.append(claim)
                    continue
            elif any(base in ident["names"] for ident in identities):
                continue
            missing.append(claim)
        if missing and unknown:
            if unknown >= len(missing):
                missing = []
            else:
                unconfirmable.extend(missing)
                missing = []
        if not missing and not unconfirmable:
            return None
        parts = []
        if missing:
            parts.append("다음 파일의 워크스페이스 저장이 확인되지 않았습니다: " + ", ".join(missing))
        if unconfirmable:
            parts.append("다음 파일은 저장 대상을 확인할 수 없습니다: " + ", ".join(unconfirmable))
        finding = {"code": "unverified_save_claim", "notice": "⚠ 확인 결과: 이번 실행에서 " + " / ".join(parts),
                   "download_only": False}
        if missing:
            finding["unverified_targets"] = missing
        if unconfirmable:
            finding["unconfirmable_targets"] = unconfirmable
        return finding
    download_only = any(item["name"] in DOWNLOAD_ONLY and not item["payload"].get("error") for item in results)
    notice = "⚠ 확인 결과: 이번 실행에서 워크스페이스 저장이 확인되지 않았습니다."
    if download_only:
        notice += " 생성된 파일은 다운로드 링크로만 제공되며 워크스페이스에는 없습니다."
    return {"code": "unverified_save_claim", "notice": notice, "download_only": download_only}


_LENGTH_CLAIM = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d{2,7})\s*(?:자|글자)(?![가-힣]*(?:로|를|이내|내외|정도로|으로)\s*(?:써|작성|요약|줄여|맞춰))")
LENGTH_CLAIM_MIN = 20


def check_length_claim(final_answer: str, messages: Iterable[Any]) -> Optional[Dict[str, Any]]:
    """CLOSE-02 A2-d: a character count stated in the answer must be a text.measure value from this run.

    A stated "N자" with no matching measurement is marked as an estimate (the answer is kept; status is
    unchanged). Numbers below LENGTH_CLAIM_MIN are not length claims (e.g. "3자 회의")."""
    claimed = []
    for match in _LENGTH_CLAIM.finditer(final_answer or ""):
        value = int(match.group(1).replace(",", ""))
        if value >= LENGTH_CLAIM_MIN:
            claimed.append(value)
    if not claimed:
        return None
    measured = set()
    for item in _tool_results(messages):
        payload = item.get("payload") or {}
        if item.get("name") in ("text.measure", "text_measure") and not payload.get("error"):
            for key in ("chars_with_spaces", "chars_without_spaces"):
                if isinstance(payload.get(key), int):
                    measured.add(payload[key])
        length = payload.get("length") if isinstance(payload.get("length"), dict) else None
        if length:
            measured.update(v for k, v in length.items() if k.startswith("chars_nfc") and isinstance(v, int))
    unverified = sorted({v for v in claimed if v not in measured})
    if not unverified:
        return None
    shown = ", ".join(f"{v:,}자" for v in unverified)
    return {"code": "unmeasured_length_claim", "values": unverified,
            "notice": f"⚠ 확인 결과: 답변의 글자 수({shown})는 측정 도구로 확인한 값이 아닌 추정입니다."}


def apply(state) -> Optional[Dict[str, Any]]:
    """Run the checks on a finished run; mutate the answer/status and return the finding (its notice is
    every notice appended, in order)."""

    answer = state.final_answer or ""
    length = check_length_claim(answer, state.messages)  # CLOSE-02 A2-d: marks an estimate, status unchanged
    finding = check_save_claim(answer, state.messages)
    if length is None and finding is None:
        return None
    checks = list(getattr(state, "claim_checks", None) or [])
    notices = []
    if finding is not None:
        notices.append(finding["notice"])
        if state.status == "completed":
            state.status = "partial"
        checks.append({"code": finding["code"], "download_only": finding["download_only"],
                       **({"unverified_targets": finding["unverified_targets"]} if finding.get("unverified_targets") else {}),
                       **({"unconfirmable_targets": finding["unconfirmable_targets"]} if finding.get("unconfirmable_targets") else {})})
    if length is not None:
        notices.append(length["notice"])
        checks.append({"code": length["code"], "values": length["values"]})
    state.final_answer = answer.rstrip() + "\n\n" + "\n\n".join(notices)
    state.claim_checks = checks
    primary = finding if finding is not None else length
    return {**primary, "notice": "\n\n".join(notices)}
