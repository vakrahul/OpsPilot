"""Cryptographic SHA-256 hash-chained immutable audit ledger for OpsPilot."""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models import AuditLog

GENESIS_HASH = "0" * 64
_audit_lock = threading.Lock()


def compute_entry_hash(
    *,
    seq: int,
    timestamp: str,
    event_type: str,
    actor: str,
    mcp_server: str,
    tool_name: str,
    workflow_run_id: str | None,
    payload_json: str,
    prev_hash: str,
) -> str:
    """Compute canonical SHA-256 digest binding this entry to the previous hash."""
    canonical = json.dumps(
        {
            "seq": seq,
            "timestamp": timestamp,
            "event_type": event_type,
            "actor": actor,
            "mcp_server": mcp_server,
            "tool_name": tool_name,
            "workflow_run_id": workflow_run_id or "",
            "payload_json": payload_json,
            "prev_hash": prev_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def append_audit_event(
    db: Session,
    *,
    event_type: str,
    actor: str,
    mcp_server: str,
    tool_name: str,
    payload: dict[str, Any],
    workflow_run_id: str | None = None,
) -> AuditLog:
    """Append a tamper-evident SHA-256 chained audit record."""
    with _audit_lock:
        latest: AuditLog | None = (
            db.query(AuditLog).order_by(AuditLog.seq.desc()).first()
        )
        next_seq = (latest.seq + 1) if latest else 1
        prev_hash = latest.entry_hash if latest else GENESIS_HASH
        timestamp_iso = datetime.now(timezone.utc).isoformat()
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)

        entry_hash = compute_entry_hash(
            seq=next_seq,
            timestamp=timestamp_iso,
            event_type=event_type,
            actor=actor,
            mcp_server=mcp_server,
            tool_name=tool_name,
            workflow_run_id=workflow_run_id,
            payload_json=payload_json,
            prev_hash=prev_hash,
        )

        record = AuditLog(
            seq=next_seq,
            timestamp=timestamp_iso,
            event_type=event_type,
            actor=actor,
            mcp_server=mcp_server,
            tool_name=tool_name,
            workflow_run_id=workflow_run_id,
            payload_json=payload_json,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
        db.add(record)
        db.flush()
        return record


def verify_audit_chain(db: Session) -> dict[str, Any]:
    """Verify the entire SHA-256 hash chain from genesis to tip."""
    entries = db.query(AuditLog).order_by(AuditLog.seq.asc()).all()
    expected_prev = GENESIS_HASH
    expected_seq = 1

    for entry in entries:
        if entry.seq != expected_seq:
            return {
                "valid": False,
                "algorithm": "SHA-256",
                "total_entries": len(entries),
                "genesis_hash": GENESIS_HASH,
                "latest_seq": entries[-1].seq if entries else 0,
                "latest_hash": entries[-1].entry_hash if entries else GENESIS_HASH,
                "broken_at_seq": entry.seq,
                "reason": f"Sequence gap detected: expected seq={expected_seq}, found seq={entry.seq}",
                "verified_at": datetime.now(timezone.utc).isoformat(),
            }
        if entry.prev_hash != expected_prev:
            return {
                "valid": False,
                "algorithm": "SHA-256",
                "total_entries": len(entries),
                "genesis_hash": GENESIS_HASH,
                "latest_seq": entries[-1].seq if entries else 0,
                "latest_hash": entries[-1].entry_hash if entries else GENESIS_HASH,
                "broken_at_seq": entry.seq,
                "reason": f"Chain link mismatch at seq={entry.seq}: prev_hash does not match prior entry_hash",
                "verified_at": datetime.now(timezone.utc).isoformat(),
            }

        recomputed = compute_entry_hash(
            seq=entry.seq,
            timestamp=entry.timestamp,
            event_type=entry.event_type,
            actor=entry.actor,
            mcp_server=entry.mcp_server,
            tool_name=entry.tool_name,
            workflow_run_id=entry.workflow_run_id,
            payload_json=entry.payload_json,
            prev_hash=entry.prev_hash,
        )
        if entry.entry_hash != recomputed:
            return {
                "valid": False,
                "algorithm": "SHA-256",
                "total_entries": len(entries),
                "genesis_hash": GENESIS_HASH,
                "latest_seq": entries[-1].seq if entries else 0,
                "latest_hash": entries[-1].entry_hash if entries else GENESIS_HASH,
                "broken_at_seq": entry.seq,
                "reason": f"Tampering detected at seq={entry.seq}: recomputed SHA-256 digest mismatch",
                "verified_at": datetime.now(timezone.utc).isoformat(),
            }

        expected_prev = entry.entry_hash
        expected_seq += 1

    return {
        "valid": True,
        "algorithm": "SHA-256",
        "total_entries": len(entries),
        "genesis_hash": GENESIS_HASH,
        "latest_seq": entries[-1].seq if entries else 0,
        "latest_hash": entries[-1].entry_hash if entries else GENESIS_HASH,
        "broken_at_seq": None,
        "reason": "All audit records verified intact against SHA-256 chain",
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }


def verify_chain(db: Session) -> bool:
    """Boolean convenience verifier for tests and compliance gates."""
    return bool(verify_audit_chain(db)["valid"])


def audit_count(db: Session) -> int:
    return int(db.query(func.count(AuditLog.id)).scalar() or 0)
