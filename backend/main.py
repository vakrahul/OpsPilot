"""FastAPI application for OpsPilot — REST APIs, 3 Real MCP JSON-RPC 2.0 Servers, and Mission Control UI."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.audit import verify_audit_chain
from backend.config import PROJECT_ROOT, settings
from backend.database import ACTIVE_DB_BACKEND, get_db, init_db, reset_db
from backend.graph_agent import resolve_approval, run_ticket_workflow, serialize_workflow_run
from backend.mcp_servers import dispatch_mcp_rpc, get_mcp_catalog
from backend.models import (
    AccessGrant,
    AuditLog,
    DepartmentBudget,
    Employee,
    FinanceApproval,
    JiraTicket,
    SlackMessage,
    WorkflowRun,
)

STATIC_DIR = PROJECT_ROOT / "static"

SCENARIO_PRESETS = [
    {
        "id": "l1-it-github",
        "badge": "L1 IT • AUTO-APPROVE",
        "badge_tone": "emerald",
        "title": "Grant GitHub Read Access",
        "subtitle": "Zero-touch L1 least-privilege IAM grant",
        "requester_email": "maya.lin@acme.io",
        "source_channel": "#it-helpdesk",
        "request_text": "Hi IT, please grant Maya Lin read access to the acme-core GitHub repository for Q4 onboarding.",
    },
    {
        "id": "fin-datadog-hitl",
        "badge": "FINANCE > $1.5K • HITL SLACK GATE",
        "badge_tone": "amber",
        "title": "$4,800 Datadog Annual Upgrade",
        "subtitle": "Routes to VP Finance in #ops-approvals",
        "requester_email": "alex.rivera@acme.io",
        "source_channel": "#finance-ops",
        "request_text": "Requesting $4,800 approval for Datadog APM annual seat upgrade for Engineering observability.",
    },
    {
        "id": "fin-openai-auto",
        "badge": "FINANCE <= $1.5K • AUTO-APPROVE",
        "badge_tone": "indigo",
        "title": "$650 OpenAI API Credits",
        "subtitle": "Auto-debits Engineering budget & issues PO",
        "requester_email": "maya.lin@acme.io",
        "source_channel": "#finance-ops",
        "request_text": "Need $650 in OpenAI API credits for Engineering evaluation benchmarks this month.",
    },
    {
        "id": "it-prod-aws-hitl",
        "badge": "ELEVATED IT • HITL SECURITY GATE",
        "badge_tone": "rose",
        "title": "Prod AWS Admin Role",
        "subtitle": "Pauses for Security Director sign-off",
        "requester_email": "priya.nair@acme.io",
        "source_channel": "#it-helpdesk",
        "request_text": "Grant Priya Nair AWS Production Admin IAM role for emergency cluster migration.",
    },
]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db(seed=True)
    yield


app = FastAPI(
    title="OpsPilot — Autonomous Enterprise Ticket & Workflow Agent",
    version=settings.app_version,
    description=(
        "LangGraph-orchestrated autonomous enterprise IT & Finance approval engine powered by "
        "3 real MCP JSON-RPC 2.0 servers (mcp-slack, mcp-jira, mcp-sql) and SHA-256 tamper-evident audit logging."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class TicketSubmitRequest(BaseModel):
    request_text: str = Field(..., min_length=5, max_length=2000)
    requester_email: str | None = None
    source_channel: str = "#it-helpdesk"


class ApprovalResolveRequest(BaseModel):
    decision: str = Field(..., pattern="^(APPROVED|REJECTED|approved|rejected)$")
    approver: str | None = None


class ReadonlySqlRequest(BaseModel):
    query: str = Field(..., min_length=6, max_length=2000)
    max_rows: int = Field(default=25, ge=1, le=100)


# ---------------------------------------------------------------------------
# Frontend Entrypoint
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def serve_ui():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        return JSONResponse({"status": "OpsPilot API running", "ui": "static/index.html not built yet"})
    return FileResponse(index_file)


# ---------------------------------------------------------------------------
# Health & MCP Discovery
# ---------------------------------------------------------------------------


@app.get("/api/health")
def health_check(db: Session = Depends(get_db)):
    audit_status = verify_audit_chain(db)
    return {
        "status": "healthy",
        "service": settings.app_name,
        "version": settings.app_version,
        "engine": "LangGraph StateGraph",
        "llm_provider": settings.active_llm_provider,
        "llm_model": settings.active_llm_model,
        "database_backend": ACTIVE_DB_BACKEND,
        "slack_live_enabled": settings.slack_live_enabled,
        "jira_live_enabled": settings.jira_live_enabled,
        "finance_auto_approve_limit_usd": settings.finance_auto_approve_limit_usd,
        "mcp_servers": [
            {"name": s["name"], "endpoint": s["endpoint"], "status": s["status"], "tool_count": len(s["tools"])}
            for s in get_mcp_catalog()
        ],
        "audit_chain_valid": audit_status["valid"],
        "audit_entries": audit_status["total_entries"],
    }


@app.get("/mcp/servers")
def list_mcp_servers():
    return {"servers": get_mcp_catalog()}


# ---------------------------------------------------------------------------
# Three Real MCP JSON-RPC 2.0 Endpoints: /mcp/slack, /mcp/jira, /mcp/sql
# ---------------------------------------------------------------------------


async def _handle_mcp_endpoint(server_slug: str, request: Request, db: Session) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error: invalid JSON payload"},
            },
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 Request object"},
            },
        )
    actor = request.headers.get("X-OpsPilot-Actor", "external-mcp-client")
    response = dispatch_mcp_rpc(server_slug, payload, db, actor=actor, auto_commit=True)
    return JSONResponse(status_code=200, content=response)


@app.post("/mcp/slack")
async def mcp_slack_endpoint(request: Request, db: Session = Depends(get_db)):
    return await _handle_mcp_endpoint("slack", request, db)


@app.post("/mcp/jira")
async def mcp_jira_endpoint(request: Request, db: Session = Depends(get_db)):
    return await _handle_mcp_endpoint("jira", request, db)


@app.post("/mcp/sql")
async def mcp_sql_endpoint(request: Request, db: Session = Depends(get_db)):
    return await _handle_mcp_endpoint("sql", request, db)


# ---------------------------------------------------------------------------
# Autonomous LangGraph Workflow APIs
# ---------------------------------------------------------------------------


@app.post("/api/tickets/submit")
def submit_ticket(req: TicketSubmitRequest, db: Session = Depends(get_db)):
    try:
        run_data = run_ticket_workflow(
            db,
            raw_request=req.request_text,
            requester_email=req.requester_email,
            source_channel=req.source_channel,
        )
        return {"ok": True, "workflow_run": run_data}
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Workflow execution error: {exc}") from exc


@app.post("/api/approvals/{run_id}/resolve")
def resolve_hitl_approval(run_id: str, req: ApprovalResolveRequest, db: Session = Depends(get_db)):
    try:
        run_data = resolve_approval(
            db,
            run_id=run_id,
            decision=req.decision,
            approver=req.approver,
        )
        return {"ok": True, "workflow_run": run_data}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Approval resolution failed: {exc}") from exc


@app.get("/api/runs/{run_id}")
def get_workflow_run(run_id: str, db: Session = Depends(get_db)):
    wf_run = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    if not wf_run:
        raise HTTPException(status_code=404, detail=f"Workflow run '{run_id}' not found")
    return serialize_workflow_run(wf_run)


# ---------------------------------------------------------------------------
# Cryptographic SHA-256 Audit Verification & Export
# ---------------------------------------------------------------------------


@app.get("/api/audit/verify")
def verify_audit_endpoint(db: Session = Depends(get_db)):
    return verify_audit_chain(db)


@app.get("/api/audit/export")
def export_audit_ledger(db: Session = Depends(get_db)):
    verification = verify_audit_chain(db)
    entries = db.query(AuditLog).order_by(AuditLog.seq.asc()).all()
    payload = {
        "service": settings.app_name,
        "verification_certificate": verification,
        "entries": [
            {
                "seq": e.seq,
                "timestamp": e.timestamp,
                "event_type": e.event_type,
                "actor": e.actor,
                "mcp_server": e.mcp_server,
                "tool_name": e.tool_name,
                "workflow_run_id": e.workflow_run_id,
                "payload": json.loads(e.payload_json or "{}"),
                "prev_hash": e.prev_hash,
                "entry_hash": e.entry_hash,
            }
            for e in entries
        ],
    }
    return JSONResponse(
        content=payload,
        headers={"Content-Disposition": 'attachment; filename="ops-pilot-audit-ledger.json"'},
    )


# ---------------------------------------------------------------------------
# Read-Only SQL Playground (routed through mcp-sql JSON-RPC 2.0)
# ---------------------------------------------------------------------------


@app.post("/api/sql/query")
def run_readonly_sql_query(req: ReadonlySqlRequest, db: Session = Depends(get_db)):
    rpc_resp = dispatch_mcp_rpc(
        "mcp-sql",
        {
            "jsonrpc": "2.0",
            "id": "ui-sql-console",
            "method": "tools/call",
            "params": {
                "name": "sql.query_readonly",
                "arguments": {"query": req.query, "max_rows": req.max_rows},
            },
        },
        db,
        actor="mission-control-sql-console",
        auto_commit=True,
    )
    return rpc_resp


# ---------------------------------------------------------------------------
# Full Live Workspace Snapshot & Demo Reset
# ---------------------------------------------------------------------------


@app.get("/api/workspace")
def get_workspace_snapshot(db: Session = Depends(get_db)):
    runs = db.query(WorkflowRun).order_by(WorkflowRun.created_at.desc()).limit(30).all()
    slack_msgs = db.query(SlackMessage).order_by(SlackMessage.id.asc()).limit(200).all()
    jira_tickets = db.query(JiraTicket).order_by(JiraTicket.id.desc()).limit(100).all()
    employees = db.query(Employee).order_by(Employee.full_name.asc()).all()
    budgets = db.query(DepartmentBudget).order_by(DepartmentBudget.department.asc()).all()
    grants = db.query(AccessGrant).order_by(AccessGrant.id.desc()).limit(50).all()
    pos = db.query(FinanceApproval).order_by(FinanceApproval.id.desc()).limit(50).all()
    audits = db.query(AuditLog).order_by(AuditLog.seq.desc()).limit(120).all()
    verification = verify_audit_chain(db)

    completed_runs = [r for r in runs if r.status in ("COMPLETED", "DENIED")]
    awaiting_runs = [r for r in runs if r.status == "AWAITING_APPROVAL"]
    avg_latency = (
        round(sum(r.latency_ms for r in runs) / len(runs), 1) if runs else 0.0
    )
    budget_guarded_usd = round(sum(p.amount_usd for p in pos), 2)
    total_remaining_usd = round(sum(b.remaining_usd for b in budgets), 2)

    return {
        "system": {
            "app_name": settings.app_name,
            "version": settings.app_version,
            "engine": "LangGraph StateGraph",
            "llm_provider": settings.active_llm_provider,
            "llm_model": settings.active_llm_model,
            "database_backend": ACTIVE_DB_BACKEND,
            "slack_live_enabled": settings.slack_live_enabled,
            "jira_live_enabled": settings.jira_live_enabled,
            "finance_auto_approve_limit_usd": settings.finance_auto_approve_limit_usd,
        },
        "mcp_servers": get_mcp_catalog(),
        "kpis": {
            "tickets_automated": len(runs),
            "tickets_completed": len(completed_runs),
            "awaiting_approval": len(awaiting_runs),
            "avg_resolution_ms": avg_latency,
            "budget_guarded_usd": budget_guarded_usd,
            "total_budget_remaining_usd": total_remaining_usd,
            "audit_events": verification["total_entries"],
            "audit_chain_valid": verification["valid"],
            "latest_hash_prefix": verification["latest_hash"][:14],
        },
        "presets": SCENARIO_PRESETS,
        "workflow_runs": [serialize_workflow_run(r) for r in runs],
        "slack_messages": [
            {
                "id": m.id,
                "message_ts": m.message_ts,
                "channel": m.channel,
                "sender_name": m.sender_name,
                "sender_role": m.sender_role,
                "is_bot": m.is_bot,
                "text": m.text,
                "message_type": m.message_type,
                "card_title": m.card_title,
                "metadata": json.loads(m.card_metadata_json or "{}"),
                "approval_status": m.approval_status,
                "resolved_by": m.resolved_by,
                "resolved_at": m.resolved_at.isoformat() if m.resolved_at else None,
                "workflow_run_id": m.workflow_run_id,
                "created_at": m.created_at.isoformat(),
            }
            for m in slack_msgs
        ],
        "jira_tickets": [
            {
                "ticket_key": t.ticket_key,
                "summary": t.summary,
                "description": t.description,
                "ticket_type": t.ticket_type,
                "status": t.status,
                "priority": t.priority,
                "requester_email": t.requester_email,
                "department": t.department,
                "assignee": t.assignee,
                "amount_usd": t.amount_usd,
                "resource_target": t.resource_target,
                "comments": json.loads(t.comments_json or "[]"),
                "workflow_run_id": t.workflow_run_id,
                "created_at": t.created_at.isoformat(),
                "updated_at": t.updated_at.isoformat(),
            }
            for t in jira_tickets
        ],
        "employees": [
            {
                "email": e.email,
                "full_name": e.full_name,
                "department": e.department,
                "title": e.title,
                "role_level": e.role_level,
                "manager_name": e.manager_name,
                "manager_email": e.manager_email,
            }
            for e in employees
        ],
        "department_budgets": [
            {
                "department": b.department,
                "fiscal_quarter": b.fiscal_quarter,
                "cost_center": b.cost_center,
                "allocated_usd": round(b.allocated_usd, 2),
                "spent_usd": round(b.spent_usd, 2),
                "remaining_usd": round(b.remaining_usd, 2),
                "utilization_pct": round((b.spent_usd / b.allocated_usd) * 100, 1) if b.allocated_usd else 0.0,
                "approver_name": b.approver_name,
            }
            for b in budgets
        ],
        "access_grants": [
            {
                "grant_code": g.grant_code,
                "employee_email": g.employee_email,
                "system_name": g.system_name,
                "role_name": g.role_name,
                "environment": g.environment,
                "status": g.status,
                "approved_by": g.approved_by,
                "jira_key": g.jira_key,
                "workflow_run_id": g.workflow_run_id,
                "granted_at": g.granted_at.isoformat(),
            }
            for g in grants
        ],
        "finance_approvals": [
            {
                "po_number": p.po_number,
                "requester_email": p.requester_email,
                "department": p.department,
                "vendor": p.vendor,
                "description": p.description,
                "amount_usd": round(p.amount_usd, 2),
                "status": p.status,
                "approved_by": p.approved_by,
                "jira_key": p.jira_key,
                "workflow_run_id": p.workflow_run_id,
                "created_at": p.created_at.isoformat(),
            }
            for p in pos
        ],
        "audit_logs": [
            {
                "seq": a.seq,
                "timestamp": a.timestamp,
                "event_type": a.event_type,
                "actor": a.actor,
                "mcp_server": a.mcp_server,
                "tool_name": a.tool_name,
                "workflow_run_id": a.workflow_run_id,
                "payload": json.loads(a.payload_json or "{}"),
                "prev_hash": a.prev_hash,
                "entry_hash": a.entry_hash,
            }
            for a in audits
        ],
        "audit_verification": verification,
    }


@app.post("/api/workspace/reset")
def reset_workspace(db: Session = Depends(get_db)):
    reset_db(db)
    return {"ok": True, "message": "Enterprise workspace re-seeded cleanly."}
