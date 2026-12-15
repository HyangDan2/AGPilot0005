"""WO-B01-S05-UAT-HF01 (WP-G) · Explicit Output Format Verification.

Activated ONLY when the request declares an explicit `OutputFormatContract`.
General conversation and free-form answers are never constrained.
System verifies syntax/structure/required items without mutating LLM output.
"""
from __future__ import annotations

import csv
import io
import json
import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field
from app.schemas.agent import OutputFormatContract


class FormatVerificationResult(BaseModel):
    ok: bool
    kind: str
    errors: List[str] = Field(default_factory=list)


_FENCED_BLOCK = re.compile(r"```(?:json|csv|markdown|md)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def _extract_payload(text: str) -> str:
    m = _FENCED_BLOCK.search(text or "")
    return (m.group(1) if m else (text or "")).strip()


def verify_output_format(
    text: str,
    contract: OutputFormatContract,
    *,
    verified_artifacts: Optional[List[str]] = None,
) -> FormatVerificationResult:
    """Validate structured output against an explicit OutputFormatContract."""
    errors: List[str] = []
    payload = _extract_payload(text)

    if contract.kind == "json":
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError as exc:
            errors.append(f"invalid_json_syntax: {exc.msg}")
            parsed = None
        if parsed is not None and contract.required_keys:
            if not isinstance(parsed, dict):
                errors.append("json_root_must_be_object_for_required_keys")
            else:
                missing = [k for k in contract.required_keys if k not in parsed]
                if missing:
                    errors.append(f"missing_required_keys: {', '.join(missing)}")

    elif contract.kind == "markdown_table":
        lines = [ln.strip() for ln in payload.splitlines() if ln.strip().startswith("|")]
        if len(lines) < 3:
            errors.append("markdown_table_requires_header_separator_and_row")
        else:
            header_cells = [c.strip() for c in lines[0].strip("|").split("|")]
            sep_cells = [c.strip() for c in lines[1].strip("|").split("|")]
            if not sep_cells or not all(re.fullmatch(r":?-{3,}:?", c) for c in sep_cells):
                errors.append("markdown_table_invalid_separator_row")
            if contract.required_columns:
                missing = [col for col in contract.required_columns if col not in header_cells]
                if missing:
                    errors.append(f"missing_required_columns: {', '.join(missing)}")

    elif contract.kind == "csv":
        rows = list(csv.reader(io.StringIO(payload)))
        non_empty = [r for r in rows if any(cell.strip() for cell in r)]
        if len(non_empty) < 2:
            errors.append("csv_requires_header_and_data_row")
        else:
            header = [c.strip() for c in non_empty[0]]
            if contract.required_columns:
                missing = [col for col in contract.required_columns if col not in header]
                if missing:
                    errors.append(f"missing_required_columns: {', '.join(missing)}")
            width = len(header)
            if any(len(r) != width for r in non_empty[1:]):
                errors.append("csv_column_count_mismatch")

    if contract.required_artifacts:
        present = set(verified_artifacts or [])
        missing_art = [a for a in contract.required_artifacts if a not in present]
        if missing_art:
            errors.append(f"missing_required_artifacts: {', '.join(missing_art)}")

    return FormatVerificationResult(ok=not errors, kind=contract.kind, errors=errors)
