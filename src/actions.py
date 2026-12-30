"""Audit-logged operations workflow actions (Approve Dispute, Mark Resolved, Escalate)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from src.db import get_connection, init_db

VALID_ACTIONS = ("APPROVE_DISPUTE", "MARK_RESOLVED", "ESCALATE", "NOTE")

ACTION_LABELS = {
    "APPROVE_DISPUTE": "Dispute Approved",
    "MARK_RESOLVED": "Resolved",
    "ESCALATE": "Escalated",
    "REPLAY_QUARANTINE": "Quarantine Replayed",
    "NOTE": "Note Added",
}


def log_exception_action(
    exception_id: str,
    order_id: str,
    action_type: str,
    actor: str = "VP Ops / Analyst",
    comment: str = "",
    db_path: Optional[Path] = None,
) -> int:
    if action_type not in VALID_ACTIONS:
        raise ValueError(f"Unsupported action_type '{action_type}'. Expected one of {VALID_ACTIONS}.")
    init_db(db_path)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_connection(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO exception_actions (exception_id, order_id, action_type, actor, comment, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (exception_id, order_id, action_type, actor.strip() or "Ops Analyst", comment.strip(), now),
        )
        conn.commit()
        return int(cur.lastrowid)


def get_latest_action_map(db_path: Optional[Path] = None) -> Dict[str, Dict]:
    """Return latest logged status per exception_id."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT ea.*
            FROM exception_actions ea
            INNER JOIN (
                SELECT exception_id, MAX(action_id) AS max_id
                FROM exception_actions
                GROUP BY exception_id
            ) latest ON ea.action_id = latest.max_id
            """
        ).fetchall()
    return {r["exception_id"]: dict(r) for r in rows}


def get_audit_log(limit: int = 100, db_path: Optional[Path] = None) -> List[Dict]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM exception_actions ORDER BY action_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]
