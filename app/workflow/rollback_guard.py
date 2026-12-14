"""WO-B01-S05 · Fail-closed Rollback Guard & S04 UNKNOWN Effect Carry-Forward.

Closes F-QA-01:
- By default (`carry_forward_unknown=False`), blocks rollback whenever S05's
  `workflow_ledger.db` contains any unresolved (`claimed` or `uncertain`) side effects.
- When operator-authorized carry-forward is enabled (`carry_forward_unknown=True`),
  atomically merges every unresolved S05 effect into the restored S04 snapshot's
  `workflow_ledger.db` as BOTH:
  1. the original S05 `uncertain` row (audit provenance), and
  2. an S04-compatible `uncertain` fence row keyed by
     `(root_run_id, f"{tool}:{arguments_digest[:12]}", f"{root_run_id}:{tool}:{arguments_digest}", scope_key)`
     using a strict S04 `StepLedgerRecord` payload so S04 HF02's own `ExecutionLedger.claim()`
     and `OmniToolRuntime.execute()` system-enforce `recovery_required` /
     `duplicate_side_effect_blocked` with zero re-execution.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from app.workflow.ledger import ExecutionLedger, StepLedgerRecord


class RollbackBlockedError(RuntimeError):
    """Raised when unresolved S05 UNKNOWN/in-flight effects block an unguarded rollback."""

    def __init__(self, code: str, message: str, unresolved: List[Dict[str, Any]]):
        super().__init__(message)
        self.code = code
        self.unresolved = unresolved


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def list_unresolved_effects(ledger_path: Path) -> List[Dict[str, Any]]:
    """Read all `claimed` or `uncertain` rows from an S05 SQLite ledger."""
    if not ledger_path.is_file():
        return []
    with sqlite3.connect(str(ledger_path)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "workflow_step_ledger" not in tables:
            return []
        rows = conn.execute(
            "SELECT run_id, step_id, idempotency_key, scope_key, attempt, status, side_effect, "
            "claimed_by, payload, claimed_at, updated_at "
            "FROM workflow_step_ledger WHERE status IN ('claimed', 'uncertain')"
        ).fetchall()
    result: List[Dict[str, Any]] = []
    for row in rows:
        record = StepLedgerRecord.model_validate_json(row[8])
        result.append({
            "run_id": row[0],
            "step_id": row[1],
            "idempotency_key": row[2],
            "scope_key": row[3],
            "attempt": row[4],
            "status": row[5],
            "side_effect": row[6],
            "claimed_by": row[7],
            "claimed_at": row[9],
            "updated_at": row[10],
            "record": record,
        })
    return result


def prepare_s04_rollback(
    s05_ledger_path: Path,
    s04_target_ledger_path: Path,
    *,
    carry_forward_unknown: bool = False,
) -> Dict[str, Any]:
    """Enforce pre-rollback UNKNOWN effect safety and optionally carry forward S04 fence rows."""
    unresolved = list_unresolved_effects(s05_ledger_path)
    summary_items = [
        {
            "run_id": item["run_id"],
            "step_id": item["step_id"],
            "idempotency_key": item["idempotency_key"],
            "scope_key": item["scope_key"],
            "status": item["status"],
            "effect": item["record"].effect.model_dump(mode="json") if item["record"].effect else None,
        }
        for item in unresolved
    ]

    if unresolved and not carry_forward_unknown:
        raise RollbackBlockedError(
            "unresolved_unknown_effects",
            f"Rollback blocked: {len(unresolved)} unresolved S05 effect(s) require reconciliation or carry-forward.",
            unresolved=summary_items,
        )

    # Ensure target S04 SQLite schema exists cleanly
    target_ledger = ExecutionLedger(s04_target_ledger_path, backend="sqlite")
    target_ledger.close()

    carried_s05_rows = 0
    carried_s04_fences = 0
    now_iso = _utcnow_iso()

    if unresolved:
        with sqlite3.connect(str(s04_target_ledger_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for item in unresolved:
                    rec: StepLedgerRecord = item["record"]
                    # 1. Preserve original S05 row as `uncertain` for audit provenance
                    s05_rec = rec.model_copy(update={
                        "status": "uncertain",
                        "error": rec.error or "s05_unknown_effect_carry_forward",
                    })
                    s05_payload = json.dumps(
                        s05_rec.model_dump(mode="json", exclude={"effect"} if s05_rec.effect is None else set()),
                        ensure_ascii=False, default=str,
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO workflow_step_ledger "
                        "(run_id, step_id, idempotency_key, scope_key, attempt, status, side_effect, "
                        " claimed_by, payload, claimed_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            item["run_id"], item["step_id"], item["idempotency_key"], item["scope_key"],
                            int(item["attempt"]), "uncertain", item["side_effect"], item["claimed_by"],
                            s05_payload, item["claimed_at"], now_iso,
                        ),
                    )
                    carried_s05_rows += 1

                    # 2. Materialize exact S04-compatible `uncertain` fence row (strict S04 payload, no `effect` key)
                    if rec.effect is not None:
                        eff = rec.effect
                        s04_run_id = eff.root_run_id
                        s04_step_id = f"{eff.tool}:{eff.arguments_digest[:12]}"
                        s04_idem_key = f"{s04_run_id}:{eff.tool}:{eff.arguments_digest}"
                        s04_scope_key = item["scope_key"]
                        s04_rec = StepLedgerRecord(
                            run_id=s04_run_id,
                            step_id=s04_step_id,
                            idempotency_key=s04_idem_key,
                            scope_key=s04_scope_key,
                            attempt=int(item["attempt"]),
                            status="uncertain",
                            side_effect=item["side_effect"],
                            claimed_by=item["claimed_by"],
                            error="s05_unknown_effect_carry_forward_requires_reconciliation",
                            claimed_at=rec.claimed_at,
                            updated_at=datetime.now(timezone.utc),
                        )
                        s04_payload = json.dumps(
                            s04_rec.model_dump(mode="json", exclude={"effect"}),
                            ensure_ascii=False, default=str,
                        )
                        conn.execute(
                            "INSERT OR REPLACE INTO workflow_step_ledger "
                            "(run_id, step_id, idempotency_key, scope_key, attempt, status, side_effect, "
                            " claimed_by, payload, claimed_at, updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                s04_run_id, s04_step_id, s04_idem_key, s04_scope_key,
                                int(item["attempt"]), "uncertain", item["side_effect"], item["claimed_by"],
                                s04_payload, item["claimed_at"], now_iso,
                            ),
                        )
                        carried_s04_fences += 1
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    return {
        "status": "ready_for_s04_boot",
        "unresolved_found": len(unresolved),
        "carried_s05_rows": carried_s05_rows,
        "carried_s04_fences": carried_s04_fences,
        "unresolved": summary_items,
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--s05-ledger", type=Path, required=True)
    parser.add_argument("--s04-ledger", type=Path, required=True)
    parser.add_argument("--carry-forward-unknown", action="store_true",
                        help="Carry forward unresolved S05 UNKNOWN effects as S04-enforced uncertain fence rows.")
    args = parser.parse_args(argv)
    try:
        report = prepare_s04_rollback(
            args.s05_ledger, args.s04_ledger, carry_forward_unknown=args.carry_forward_unknown,
        )
    except RollbackBlockedError as exc:
        print(json.dumps({"blocked": True, "code": exc.code, "message": str(exc),
                          "unresolved": exc.unresolved}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
