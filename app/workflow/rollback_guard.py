"""WO-B01-S05 · Fail-closed Rollback Guard & S04 UNKNOWN Effect Carry-Forward.

Closes F-QA-01 and WO-B01-S05-UAT-HF01 §4.2 / §16.3 residual corrections:
- Fail-closed on missing S05 ledger path, missing `workflow_step_ledger` table,
  corrupted SQLite DB, permission errors, or schema mismatch (unless
  `allow_fresh_install=True` is explicitly passed for a verified empty install).
- By default (`carry_forward_unknown=False`), blocks rollback whenever S05's
  `workflow_ledger.db` contains any unresolved (`claimed` or `uncertain`) side effects.
- With `carry_forward_unknown=True`, atomically merges every unresolved S05 effect
  into the restored S04 snapshot's `workflow_ledger.db` as BOTH:
  1. the original S05 `uncertain` row (audit provenance), and
  2. an S04-compatible `uncertain` fence row keyed by
     `(root_run_id, f"{tool}:{arguments_digest[:12]}", f"{root_run_id}:{tool}:{arguments_digest}", scope_key)`
     using a strict S04 `StepLedgerRecord` payload so S04 Native/Core's own
     `ExecutionLedger.claim()` + `OmniToolRuntime.execute()` system-enforce
     `recovery_required` / `duplicate_side_effect_blocked` with zero re-execution.
- `execute_guarded_s04_rollback()` is the supported single-entrypoint rollback
  helper that enforces `prepare_s04_rollback()` before completing S04 restoration.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from app.workflow.ledger import ExecutionLedger, StepLedgerRecord

REQUIRED_LEDGER_COLUMNS = frozenset({
    "run_id", "step_id", "idempotency_key", "scope_key",
    "attempt", "status", "side_effect", "claimed_by",
    "payload", "claimed_at", "updated_at",
})


class RollbackBlockedError(RuntimeError):
    """Raised when rollback cannot proceed safely (unresolved effects or invalid/corrupt ledger)."""

    def __init__(self, code: str, message: str, unresolved: List[Dict[str, Any]] | None = None):
        super().__init__(message)
        self.code = code
        self.unresolved = unresolved or []


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def list_unresolved_effects(ledger_path: Path, *, allow_fresh_install: bool = False) -> List[Dict[str, Any]]:
    """Read all `claimed` or `uncertain` rows from an S05 SQLite ledger.

    Fail-closed on missing file, missing table, schema mismatch, permission error,
    or corrupted SQLite DB (unless `allow_fresh_install=True` for a confirmed empty install).
    """
    if not ledger_path.exists():
        if allow_fresh_install:
            return []
        raise RollbackBlockedError(
            "ledger_missing",
            f"Rollback blocked: S05 ledger not found at {ledger_path}. Verify path or confirm fresh install.",
        )
    if not ledger_path.is_file():
        raise RollbackBlockedError(
            "ledger_invalid_path",
            f"Rollback blocked: S05 ledger path is not a regular file: {ledger_path}",
        )
    try:
        with sqlite3.connect(str(ledger_path)) as conn:
            integrity = conn.execute("PRAGMA quick_check").fetchone()
            if not integrity or str(integrity[0]).lower() != "ok":
                raise RollbackBlockedError(
                    "ledger_corrupted",
                    f"Rollback blocked: SQLite integrity check failed for {ledger_path}: {integrity}",
                )
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "workflow_step_ledger" not in tables:
                raise RollbackBlockedError(
                    "ledger_table_missing",
                    f"Rollback blocked: required table workflow_step_ledger missing in {ledger_path}.",
                )
            cols = {row[1] for row in conn.execute("PRAGMA table_info(workflow_step_ledger)").fetchall()}
            missing_cols = sorted(REQUIRED_LEDGER_COLUMNS - cols)
            if missing_cols:
                raise RollbackBlockedError(
                    "ledger_schema_mismatch",
                    f"Rollback blocked: missing ledger columns {', '.join(missing_cols)} in {ledger_path}.",
                )
            rows = conn.execute(
                "SELECT run_id, step_id, idempotency_key, scope_key, attempt, status, side_effect, "
                "claimed_by, payload, claimed_at, updated_at "
                "FROM workflow_step_ledger WHERE status IN ('claimed', 'uncertain')"
            ).fetchall()
    except RollbackBlockedError:
        raise
    except (sqlite3.Error, OSError, PermissionError) as exc:
        raise RollbackBlockedError(
            "ledger_unreadable_or_corrupted",
            f"Rollback blocked: unable to read S05 ledger {ledger_path}: {exc}",
        ) from exc

    result: List[Dict[str, Any]] = []
    for row in rows:
        try:
            record = StepLedgerRecord.model_validate_json(row[8])
        except Exception as exc:
            raise RollbackBlockedError(
                "ledger_payload_corrupted",
                f"Rollback blocked: corrupted ledger payload for run {row[0]}/{row[1]}: {exc}",
            ) from exc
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
    allow_fresh_install: bool = False,
) -> Dict[str, Any]:
    """Enforce pre-rollback UNKNOWN effect safety and optionally carry forward S04 fence rows."""
    unresolved = list_unresolved_effects(s05_ledger_path, allow_fresh_install=allow_fresh_install)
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


def execute_guarded_s04_rollback(
    s05_state_dir: Path,
    s04_snapshot_dir: Path,
    rollback_target_dir: Path,
    *,
    carry_forward_unknown: bool = False,
    allow_fresh_install: bool = False,
) -> Dict[str, Any]:
    """Supported single-entrypoint rollback that enforces Rollback Guard before finalizing restore."""
    if not s04_snapshot_dir.is_dir():
        raise RollbackBlockedError("snapshot_missing", f"S04 snapshot directory not found: {s04_snapshot_dir}")
    s05_ledger = s05_state_dir / "workflow_ledger.db"
    # Validate S05 ledger BEFORE touching rollback_target_dir
    unresolved = list_unresolved_effects(s05_ledger, allow_fresh_install=allow_fresh_install)
    if unresolved and not carry_forward_unknown:
        raise RollbackBlockedError(
            "unresolved_unknown_effects",
            f"Rollback blocked: {len(unresolved)} unresolved S05 effect(s) require reconciliation or carry-forward.",
            unresolved=[{"run_id": i["run_id"], "step_id": i["step_id"], "status": i["status"]} for i in unresolved],
        )
    if rollback_target_dir.exists():
        shutil.rmtree(rollback_target_dir)
    shutil.copytree(s04_snapshot_dir, rollback_target_dir)
    guard_report = prepare_s04_rollback(
        s05_ledger,
        rollback_target_dir / "workflow_ledger.db",
        carry_forward_unknown=carry_forward_unknown,
        allow_fresh_install=allow_fresh_install,
    )
    return {
        "rollback_target_dir": str(rollback_target_dir),
        "s05_state_preserved": str(s05_state_dir),
        **guard_report,
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--s05-ledger", type=Path, required=True)
    parser.add_argument("--s04-ledger", type=Path, required=True)
    parser.add_argument("--carry-forward-unknown", action="store_true",
                        help="Carry forward unresolved S05 UNKNOWN effects as S04-enforced uncertain fence rows.")
    parser.add_argument("--allow-fresh-install", action="store_true",
                        help="Explicitly allow rollback when S05 ledger file does not exist (fresh install only).")
    args = parser.parse_args(argv)
    try:
        report = prepare_s04_rollback(
            args.s05_ledger, args.s04_ledger,
            carry_forward_unknown=args.carry_forward_unknown,
            allow_fresh_install=args.allow_fresh_install,
        )
    except RollbackBlockedError as exc:
        print(json.dumps({"blocked": True, "code": exc.code, "message": str(exc),
                          "unresolved": exc.unresolved}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
