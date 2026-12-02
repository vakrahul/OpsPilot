"""Three real MCP (Model Context Protocol) JSON-RPC 2.0 servers for OpsPilot:

1. `mcp-slack`  -> mounted at `/mcp/slack`
2. `mcp-jira`   -> mounted at `/mcp/jira`
3. `mcp-sql`    -> mounted at `/mcp/sql`

Each server implements standard MCP JSON-RPC 2.0 methods:
  - `initialize`
  - `tools/list`
  - `tools/call`

Every `tools/call` invocation automatically records an immutable SHA-256
hash-chained entry into `audit_logs`.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.audit import append_audit_event
from backend.config import settings
from backend.models import (
    AccessGrant,
    DepartmentBudget,
    Employee,
    FinanceApproval,
    JiraTicket,
    SlackMessage,
)

logger = logging.getLogger("opspilot.mcp")

MCP_PROTOCOL_VERSION = "2024-11-05"

# ---------------------------------------------------------------------------
# Strict Read-Only SQL Guard for `sql.query_readonly`
# ---------------------------------------------------------------------------

_FORBIDDEN_SQL_PATTERN = re.compile(
    r"\b("
    r"INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|REPLACE|MERGE|"
    r"ATTACH|DETACH|PRAGMA|GRANT|REVOKE|EXEC|EXECUTE|CALL|COPY|VACUUM|"
    r"COMMIT|ROLLBACK|SAVEPOINT|LOCK|UNLOCK|LOAD_EXTENSION|OUTFILE|DUMPFILE"
    r")\b",
    re.IGNORECASE,
)

_SQL_COMMENT_OR_MULTI_PATTERN = re.compile(r"(--|/\*|\*/|;)", re.IGNORECASE)

_ALLOWED_READONLY_TABLES = {
    "employees",
    "department_budgets",
    "access_grants",
    "finance_approvals",
    "jira_tickets",
    "slack_messages",
    "workflow_runs",
    "audit_logs",
}


def validate_readonly_sql(query: str) -> tuple[bool, str]:
    """Validate that a SQL query is strictly single-statement read-only SELECT."""
    if not query or not query.strip():
        return False, "SQL query cannot be empty."

    cleaned = query.strip()
    # Allow a single optional trailing semicolon by stripping it before checking multi-statement
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()

    if _SQL_COMMENT_OR_MULTI_PATTERN.search(cleaned):
        return False, "SQL guard rejected query: comments (--, /* */) and multi-statement semicolons are forbidden."

    upper = cleaned.upper()
    if not (upper.startswith("SELECT ") or upper.startswith("WITH ")):
        return False, "SQL guard rejected query: only read-only SELECT queries are permitted."

    forbidden_match = _FORBIDDEN_SQL_PATTERN.search(cleaned)
    if forbidden_match:
        return (
            False,
            f"SQL guard rejected query: forbidden DDL/DML keyword '{forbidden_match.group(1).upper()}' detected.",
        )

    # Check referenced tables in FROM / JOIN clauses against allowed enterprise tables
    table_refs = re.findall(r"\b(?:FROM|JOIN)\s+([a-zA-Z_][a-zA-Z0-9_]*)", cleaned, re.IGNORECASE)
    for tbl in table_refs:
        if tbl.lower() not in _ALLOWED_READONLY_TABLES:
            return (
                False,
                f"SQL guard rejected query: table '{tbl}' is not in the permitted read-only catalog.",
            )

    return True, cleaned


# ---------------------------------------------------------------------------
# Optional Live Outbound Slack / Jira Integration Dispatchers
# ---------------------------------------------------------------------------


def _maybe_dispatch_live_slack(channel: str, text_body: str) -> str | None:
    if not settings.slack_live_enabled:
        return None
    try:
        resp = httpx.post(
            "https://slack.com/api/chat.postMessage",
            headers={"Authorization": f"Bearer {settings.slack_bot_token}"},
            json={"channel": channel, "text": text_body},
            timeout=6.0,
        )
        data = resp.json()
        if data.get("ok"):
            return str(data.get("ts"))
        logger.warning("Live Slack dispatch returned error: %s", data.get("error"))
    except Exception as exc:
        logger.warning("Live Slack dispatch skipped due to error: %s", exc)
    return None


def _maybe_dispatch_live_jira(summary: str, description: str, priority: str) -> str | None:
    if not settings.jira_live_enabled:
        return None
    try:
        payload = {
            "fields": {
                "project": {"key": settings.jira_project_key},
                "summary": summary,
                "description": {
                    "type": "doc",
                    "version": 1,
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": description}],
                        }
                    ],
                },
                "issuetype": {"name": "Task"},
                "priority": {"name": priority},
            }
        }
        resp = httpx.post(
            f"{settings.jira_base_url}/rest/api/3/issue",
            auth=(settings.jira_email, settings.jira_api_token),
            json=payload,
            timeout=8.0,
        )
        if resp.status_code in (200, 201):
            return str(resp.json().get("key"))
        logger.warning("Live Jira dispatch returned HTTP %s", resp.status_code)
    except Exception as exc:
        logger.warning("Live Jira dispatch skipped due to error: %s", exc)
    return None


# ---------------------------------------------------------------------------
# Tool Implementations — mcp-slack
# ---------------------------------------------------------------------------


def _next_slack_ts() -> str:
    return f"{time.time():.6f}"


def _slack_post_message(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    channel = str(args.get("channel") or "#it-helpdesk")
    if not channel.startswith("#"):
        channel = f"#{channel}"
    text_body = str(args.get("text") or "").strip()
    if not text_body:
        raise ValueError("Missing required parameter: text")

    sender_name = str(args.get("sender_name") or "OpsPilot")
    sender_role = str(args.get("sender_role") or "Autonomous IT & Finance Agent")
    is_bot = bool(args.get("is_bot", True))
    message_type = str(args.get("message_type") or "message")
    metadata = args.get("metadata") or {}
    run_id = args.get("workflow_run_id") or workflow_run_id

    external_ts = _maybe_dispatch_live_slack(channel, text_body)

    msg = SlackMessage(
        message_ts=_next_slack_ts(),
        channel=channel,
        sender_name=sender_name,
        sender_role=sender_role,
        is_bot=is_bot,
        text=text_body,
        message_type=message_type,
        card_metadata_json=json.dumps(metadata, default=str),
        approval_status="NONE",
        external_ts=external_ts,
        workflow_run_id=run_id,
    )
    db.add(msg)
    db.flush()
    return {
        "ok": True,
        "message_id": msg.id,
        "message_ts": msg.message_ts,
        "channel": msg.channel,
        "external_synced": bool(external_ts),
        "text": msg.text,
    }


def _slack_post_approval_card(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    channel = str(args.get("channel") or settings.slack_approval_channel)
    if not channel.startswith("#"):
        channel = f"#{channel}"
    card_title = str(args.get("card_title") or "Approval Required")
    text_body = str(args.get("text") or "").strip()
    if not text_body:
        raise ValueError("Missing required parameter: text")

    run_id = str(args.get("workflow_run_id") or workflow_run_id or "")
    metadata = {
        "workflow_run_id": run_id,
        "jira_key": args.get("jira_key"),
        "requester_email": args.get("requester_email"),
        "requester_name": args.get("requester_name"),
        "department": args.get("department"),
        "ticket_type": args.get("ticket_type"),
        "risk_level": args.get("risk_level", "HIGH"),
        "amount_usd": args.get("amount_usd"),
        "resource_target": args.get("resource_target"),
        "approver_name": args.get("approver_name"),
        "approver_role": args.get("approver_role"),
        "policy_reason": args.get("policy_reason"),
        "budget_remaining_usd": args.get("budget_remaining_usd"),
    }

    external_ts = _maybe_dispatch_live_slack(channel, f"[APPROVAL REQUIRED] {card_title}: {text_body}")

    msg = SlackMessage(
        message_ts=_next_slack_ts(),
        channel=channel,
        sender_name="OpsPilot",
        sender_role="Governance Gatekeeper",
        is_bot=True,
        text=text_body,
        message_type="approval_card",
        card_title=card_title,
        card_metadata_json=json.dumps(metadata, default=str),
        approval_status="PENDING",
        external_ts=external_ts,
        workflow_run_id=run_id or None,
    )
    db.add(msg)
    db.flush()
    return {
        "ok": True,
        "message_id": msg.id,
        "message_ts": msg.message_ts,
        "channel": msg.channel,
        "card_title": msg.card_title,
        "approval_status": msg.approval_status,
        "external_synced": bool(external_ts),
    }


def _slack_resolve_approval_card(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    decision = str(args.get("decision") or "").upper()
    if decision not in ("APPROVED", "REJECTED"):
        raise ValueError("decision must be 'APPROVED' or 'REJECTED'")

    approver = str(args.get("approver") or "Enterprise Approver")
    message_id = args.get("message_id")
    run_id = args.get("workflow_run_id") or workflow_run_id

    card: SlackMessage | None = None
    if message_id is not None:
        card = db.query(SlackMessage).filter(SlackMessage.id == int(message_id)).first()
    elif run_id:
        card = (
            db.query(SlackMessage)
            .filter(
                SlackMessage.workflow_run_id == str(run_id),
                SlackMessage.message_type == "approval_card",
            )
            .order_by(SlackMessage.id.desc())
            .first()
        )

    if not card:
        raise ValueError("Approval card not found for given message_id or workflow_run_id")

    card.approval_status = decision
    card.resolved_by = approver
    card.resolved_at = datetime.now(timezone.utc)
    db.flush()

    return {
        "ok": True,
        "message_id": card.id,
        "channel": card.channel,
        "approval_status": card.approval_status,
        "resolved_by": card.resolved_by,
        "resolved_at": card.resolved_at.isoformat() if card.resolved_at else None,
    }


def _slack_list_messages(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    channel = args.get("channel")
    limit = min(max(int(args.get("limit", 50)), 1), 200)
    query = db.query(SlackMessage)
    if channel:
        ch = str(channel)
        if not ch.startswith("#"):
            ch = f"#{ch}"
        query = query.filter(SlackMessage.channel == ch)
    rows = query.order_by(SlackMessage.id.desc()).limit(limit).all()
    rows.reverse()
    return {
        "ok": True,
        "count": len(rows),
        "messages": [
            {
                "id": r.id,
                "message_ts": r.message_ts,
                "channel": r.channel,
                "sender_name": r.sender_name,
                "sender_role": r.sender_role,
                "is_bot": r.is_bot,
                "text": r.text,
                "message_type": r.message_type,
                "card_title": r.card_title,
                "metadata": json.loads(r.card_metadata_json or "{}"),
                "approval_status": r.approval_status,
                "resolved_by": r.resolved_by,
                "workflow_run_id": r.workflow_run_id,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------------------
# Tool Implementations — mcp-jira
# ---------------------------------------------------------------------------


def _next_jira_key(db: Session) -> str:
    prefix = settings.jira_project_key
    existing = db.query(JiraTicket.ticket_key).all()
    max_num = 100
    for (key,) in existing:
        if key and "-" in key:
            try:
                num = int(key.rsplit("-", 1)[1])
                if num > max_num:
                    max_num = num
            except ValueError:
                pass
    return f"{prefix}-{max_num + 1}"


def _jira_create_ticket(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    summary = str(args.get("summary") or "").strip()
    if not summary:
        raise ValueError("Missing required parameter: summary")

    description = str(args.get("description") or summary)
    ticket_type = str(args.get("ticket_type") or "IT_ACCESS")
    priority = str(args.get("priority") or "Medium")
    requester_email = str(args.get("requester_email") or settings.default_requester_email)
    department = str(args.get("department") or "Engineering")
    assignee = str(args.get("assignee") or "OpsPilot Autonomous Agent")
    amount_usd = args.get("amount_usd")
    resource_target = args.get("resource_target")
    run_id = args.get("workflow_run_id") or workflow_run_id

    ticket_key = _next_jira_key(db)
    external_key = _maybe_dispatch_live_jira(summary, description, priority)

    comments = [
        {
            "author": "OpsPilot Agent",
            "body": f"Ticket auto-created via `mcp-jira` with enriched SQL employee & budget context (Run: {run_id or 'direct-rpc'}).",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    ]

    ticket = JiraTicket(
        ticket_key=ticket_key,
        summary=summary,
        description=description,
        ticket_type=ticket_type,
        status="OPEN",
        priority=priority,
        requester_email=requester_email,
        department=department,
        assignee=assignee,
        amount_usd=float(amount_usd) if amount_usd is not None else None,
        resource_target=str(resource_target) if resource_target else None,
        comments_json=json.dumps(comments),
        external_key=external_key,
        workflow_run_id=run_id,
    )
    db.add(ticket)
    db.flush()
    return {
        "ok": True,
        "ticket_key": ticket.ticket_key,
        "status": ticket.status,
        "priority": ticket.priority,
        "summary": ticket.summary,
        "external_key": external_key,
    }


def _jira_transition_ticket(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    ticket_key = str(args.get("ticket_key") or "").strip().upper()
    new_status = str(args.get("status") or "").strip().upper()
    valid_statuses = {"OPEN", "IN_REVIEW", "APPROVED", "RESOLVED", "REJECTED"}
    if new_status not in valid_statuses:
        raise ValueError(f"Invalid Jira status '{new_status}'. Allowed: {sorted(valid_statuses)}")

    ticket = db.query(JiraTicket).filter(JiraTicket.ticket_key == ticket_key).first()
    if not ticket:
        raise ValueError(f"Jira ticket '{ticket_key}' not found")

    prev_status = ticket.status
    ticket.status = new_status
    if args.get("assignee"):
        ticket.assignee = str(args["assignee"])

    comment_text = args.get("comment")
    if comment_text:
        comments = json.loads(ticket.comments_json or "[]")
        comments.append(
            {
                "author": str(args.get("author") or "OpsPilot Agent"),
                "body": str(comment_text),
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        ticket.comments_json = json.dumps(comments)

    db.flush()
    return {
        "ok": True,
        "ticket_key": ticket.ticket_key,
        "previous_status": prev_status,
        "status": ticket.status,
        "assignee": ticket.assignee,
    }


def _jira_add_comment(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    ticket_key = str(args.get("ticket_key") or "").strip().upper()
    body = str(args.get("body") or "").strip()
    if not ticket_key or not body:
        raise ValueError("Missing required parameters: ticket_key and body")

    ticket = db.query(JiraTicket).filter(JiraTicket.ticket_key == ticket_key).first()
    if not ticket:
        raise ValueError(f"Jira ticket '{ticket_key}' not found")

    comments = json.loads(ticket.comments_json or "[]")
    comment_obj = {
        "author": str(args.get("author") or "OpsPilot Agent"),
        "body": body,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    comments.append(comment_obj)
    ticket.comments_json = json.dumps(comments)
    db.flush()
    return {
        "ok": True,
        "ticket_key": ticket.ticket_key,
        "comment_count": len(comments),
        "comment": comment_obj,
    }


def _jira_list_tickets(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    status = args.get("status")
    ticket_type = args.get("ticket_type")
    query = db.query(JiraTicket)
    if status:
        query = query.filter(JiraTicket.status == str(status).upper())
    if ticket_type:
        query = query.filter(JiraTicket.ticket_type == str(ticket_type).upper())
    rows = query.order_by(JiraTicket.id.desc()).limit(100).all()
    return {
        "ok": True,
        "count": len(rows),
        "tickets": [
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
            for t in rows
        ],
    }


# ---------------------------------------------------------------------------
# Tool Implementations — mcp-sql
# ---------------------------------------------------------------------------


def _sql_lookup_employee(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    email = str(args.get("email") or "").strip().lower()
    name = str(args.get("name") or "").strip()

    emp: Employee | None = None
    if email:
        emp = db.query(Employee).filter(Employee.email.ilike(email)).first()
    if not emp and name:
        emp = db.query(Employee).filter(Employee.full_name.ilike(f"%{name}%")).first()

    if not emp:
        return {"ok": True, "found": False, "employee": None, "active_grants": []}

    grants = (
        db.query(AccessGrant)
        .filter(AccessGrant.employee_email == emp.email, AccessGrant.status == "ACTIVE")
        .all()
    )
    return {
        "ok": True,
        "found": True,
        "employee": {
            "email": emp.email,
            "full_name": emp.full_name,
            "department": emp.department,
            "title": emp.title,
            "role_level": emp.role_level,
            "manager_email": emp.manager_email,
            "manager_name": emp.manager_name,
            "is_active": emp.is_active,
        },
        "active_grants": [
            {
                "grant_code": g.grant_code,
                "system_name": g.system_name,
                "role_name": g.role_name,
                "environment": g.environment,
            }
            for g in grants
        ],
    }


def _sql_check_dept_budget(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    department = str(args.get("department") or "").strip()
    requested_amount = float(args.get("requested_amount_usd") or 0.0)
    if not department:
        raise ValueError("Missing required parameter: department")

    budget = (
        db.query(DepartmentBudget)
        .filter(DepartmentBudget.department.ilike(department))
        .first()
    )
    if not budget:
        return {
            "ok": True,
            "found": False,
            "department": department,
            "sufficient_budget": False,
        }

    sufficient = budget.remaining_usd >= requested_amount
    return {
        "ok": True,
        "found": True,
        "department": budget.department,
        "fiscal_quarter": budget.fiscal_quarter,
        "cost_center": budget.cost_center,
        "allocated_usd": round(budget.allocated_usd, 2),
        "spent_usd": round(budget.spent_usd, 2),
        "remaining_usd": round(budget.remaining_usd, 2),
        "requested_amount_usd": round(requested_amount, 2),
        "sufficient_budget": sufficient,
        "projected_remaining_usd": round(budget.remaining_usd - requested_amount, 2),
        "approver_name": budget.approver_name,
        "approver_email": budget.approver_email,
    }


def _sql_grant_access(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    employee_email = str(args.get("employee_email") or "").strip().lower()
    system_name = str(args.get("system_name") or "").strip()
    role_name = str(args.get("role_name") or "Read Access").strip()
    environment = str(args.get("environment") or "corp").strip().lower()
    approved_by = str(args.get("approved_by") or "OpsPilot Autonomous Policy")
    jira_key = args.get("jira_key")
    run_id = args.get("workflow_run_id") or workflow_run_id

    if not employee_email or not system_name:
        raise ValueError("Missing required parameters: employee_email and system_name")

    existing = (
        db.query(AccessGrant)
        .filter(
            AccessGrant.employee_email == employee_email,
            AccessGrant.system_name == system_name,
            AccessGrant.role_name == role_name,
            AccessGrant.environment == environment,
            AccessGrant.status == "ACTIVE",
        )
        .first()
    )
    if existing:
        return {
            "ok": True,
            "already_provisioned": True,
            "grant_code": existing.grant_code,
            "employee_email": existing.employee_email,
            "system_name": existing.system_name,
            "role_name": existing.role_name,
            "environment": existing.environment,
            "status": existing.status,
            "approved_by": existing.approved_by,
        }

    grant_code = f"GRT-{uuid.uuid4().hex[:6].upper()}"
    grant = AccessGrant(
        grant_code=grant_code,
        employee_email=employee_email,
        system_name=system_name,
        role_name=role_name,
        environment=environment,
        status="ACTIVE",
        approved_by=approved_by,
        jira_key=str(jira_key) if jira_key else None,
        workflow_run_id=run_id,
    )
    db.add(grant)
    db.flush()
    return {
        "ok": True,
        "already_provisioned": False,
        "grant_code": grant.grant_code,
        "employee_email": grant.employee_email,
        "system_name": grant.system_name,
        "role_name": grant.role_name,
        "environment": grant.environment,
        "status": grant.status,
        "approved_by": grant.approved_by,
        "jira_key": grant.jira_key,
    }


def _sql_commit_expense(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    requester_email = str(args.get("requester_email") or "").strip().lower()
    department = str(args.get("department") or "").strip()
    vendor = str(args.get("vendor") or "Enterprise Vendor").strip()
    description = str(args.get("description") or f"Approved spend for {vendor}").strip()
    amount_usd = float(args.get("amount_usd") or 0.0)
    approved_by = str(args.get("approved_by") or "OpsPilot Autonomous Policy")
    jira_key = args.get("jira_key")
    run_id = args.get("workflow_run_id") or workflow_run_id

    if amount_usd <= 0:
        raise ValueError("amount_usd must be greater than zero")

    budget = (
        db.query(DepartmentBudget)
        .filter(DepartmentBudget.department.ilike(department))
        .first()
    )
    if not budget:
        raise ValueError(f"Department budget not found for '{department}'")
    if budget.remaining_usd < amount_usd:
        raise ValueError(
            f"Insufficient department budget for {budget.department}: "
            f"requested ${amount_usd:,.2f}, remaining ${budget.remaining_usd:,.2f}"
        )

    previous_remaining = round(budget.remaining_usd, 2)
    budget.spent_usd = round(budget.spent_usd + amount_usd, 2)
    budget.remaining_usd = round(budget.remaining_usd - amount_usd, 2)

    po_number = f"PO-2026-{uuid.uuid4().hex[:4].upper()}"
    po = FinanceApproval(
        po_number=po_number,
        requester_email=requester_email,
        department=budget.department,
        vendor=vendor,
        description=description,
        amount_usd=round(amount_usd, 2),
        status="APPROVED",
        approved_by=approved_by,
        jira_key=str(jira_key) if jira_key else None,
        workflow_run_id=run_id,
    )
    db.add(po)
    db.flush()

    return {
        "ok": True,
        "po_number": po.po_number,
        "department": budget.department,
        "vendor": po.vendor,
        "amount_usd": po.amount_usd,
        "previous_remaining_usd": previous_remaining,
        "new_remaining_usd": budget.remaining_usd,
        "new_spent_usd": budget.spent_usd,
        "approved_by": po.approved_by,
        "jira_key": po.jira_key,
    }


def _sql_query_readonly(db: Session, args: dict[str, Any], workflow_run_id: str | None) -> dict[str, Any]:
    raw_query = str(args.get("query") or "")
    allowed, validated_or_err = validate_readonly_sql(raw_query)
    if not allowed:
        raise PermissionError(validated_or_err)

    max_rows = min(max(int(args.get("max_rows", 50)), 1), 100)
    result = db.execute(text(validated_or_err))
    columns = list(result.keys())
    fetched = result.fetchmany(max_rows)
    rows = [dict(zip(columns, row)) for row in fetched]
    return {
        "ok": True,
        "query": validated_or_err,
        "columns": columns,
        "row_count": len(rows),
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# MCP Server Registry & Tool Schemas
# ---------------------------------------------------------------------------

ToolHandler = Callable[[Session, dict[str, Any], str | None], dict[str, Any]]

MCP_SERVERS: dict[str, dict[str, Any]] = {
    "mcp-slack": {
        "slug": "slack",
        "name": "mcp-slack",
        "version": "1.0.0",
        "description": "Enterprise Slack messaging & interactive HITL approval workflow server",
        "tools": {
            "slack.post_message": {
                "description": "Post a message or notification to a Slack channel (#it-helpdesk, #finance-ops, #ops-approvals).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "channel": {"type": "string", "description": "Target Slack channel name"},
                        "text": {"type": "string", "description": "Message body"},
                        "sender_name": {"type": "string"},
                        "sender_role": {"type": "string"},
                        "is_bot": {"type": "boolean"},
                        "message_type": {"type": "string"},
                    },
                    "required": ["channel", "text"],
                },
                "handler": _slack_post_message,
            },
            "slack.post_approval_card": {
                "description": "Post an interactive HITL approval card with Approve/Reject actions to #ops-approvals.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "channel": {"type": "string"},
                        "card_title": {"type": "string"},
                        "text": {"type": "string"},
                        "workflow_run_id": {"type": "string"},
                        "jira_key": {"type": "string"},
                        "requester_email": {"type": "string"},
                        "department": {"type": "string"},
                        "risk_level": {"type": "string"},
                        "amount_usd": {"type": "number"},
                        "resource_target": {"type": "string"},
                        "approver_name": {"type": "string"},
                        "approver_role": {"type": "string"},
                    },
                    "required": ["card_title", "text"],
                },
                "handler": _slack_post_approval_card,
            },
            "slack.resolve_approval_card": {
                "description": "Resolve a pending interactive Slack approval card as APPROVED or REJECTED.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "message_id": {"type": "integer"},
                        "workflow_run_id": {"type": "string"},
                        "decision": {"type": "string", "enum": ["APPROVED", "REJECTED"]},
                        "approver": {"type": "string"},
                    },
                    "required": ["decision", "approver"],
                },
                "handler": _slack_resolve_approval_card,
            },
            "slack.list_messages": {
                "description": "List recent Slack messages, optionally filtered by channel.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "channel": {"type": "string"},
                        "limit": {"type": "integer", "default": 50},
                    },
                },
                "handler": _slack_list_messages,
            },
        },
    },
    "mcp-jira": {
        "slug": "jira",
        "name": "mcp-jira",
        "version": "1.0.0",
        "description": "Enterprise Jira ITSM & Finance ticket tracking MCP server",
        "tools": {
            "jira.create_ticket": {
                "description": "Create a new tracked Jira issue (OPS-xxx) with enriched metadata.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string"},
                        "description": {"type": "string"},
                        "ticket_type": {"type": "string"},
                        "priority": {"type": "string"},
                        "requester_email": {"type": "string"},
                        "department": {"type": "string"},
                        "assignee": {"type": "string"},
                        "amount_usd": {"type": "number"},
                        "resource_target": {"type": "string"},
                    },
                    "required": ["summary"],
                },
                "handler": _jira_create_ticket,
            },
            "jira.transition_ticket": {
                "description": "Transition a Jira ticket status (OPEN, IN_REVIEW, APPROVED, RESOLVED, REJECTED).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "ticket_key": {"type": "string"},
                        "status": {
                            "type": "string",
                            "enum": ["OPEN", "IN_REVIEW", "APPROVED", "RESOLVED", "REJECTED"],
                        },
                        "comment": {"type": "string"},
                        "author": {"type": "string"},
                        "assignee": {"type": "string"},
                    },
                    "required": ["ticket_key", "status"],
                },
                "handler": _jira_transition_ticket,
            },
            "jira.add_comment": {
                "description": "Append an audit or agent comment to an existing Jira ticket.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "ticket_key": {"type": "string"},
                        "body": {"type": "string"},
                        "author": {"type": "string"},
                    },
                    "required": ["ticket_key", "body"],
                },
                "handler": _jira_add_comment,
            },
            "jira.list_tickets": {
                "description": "List Jira tickets optionally filtered by status or ticket_type.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string"},
                        "ticket_type": {"type": "string"},
                    },
                },
                "handler": _jira_list_tickets,
            },
        },
    },
    "mcp-sql": {
        "slug": "sql",
        "name": "mcp-sql",
        "version": "1.0.0",
        "description": "Internal Enterprise SQL DB MCP server with IAM grants, live budget ledger, and strict read-only SQL guard",
        "tools": {
            "sql.lookup_employee": {
                "description": "Look up employee directory record, reporting manager, and active IAM grants.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "email": {"type": "string"},
                        "name": {"type": "string"},
                    },
                },
                "handler": _sql_lookup_employee,
            },
            "sql.check_dept_budget": {
                "description": "Inspect live quarterly department budget and validate requested spend availability.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "department": {"type": "string"},
                        "requested_amount_usd": {"type": "number", "default": 0},
                    },
                    "required": ["department"],
                },
                "handler": _sql_check_dept_budget,
            },
            "sql.grant_access": {
                "description": "Provision an IAM/SaaS access grant record in internal enterprise SQL.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "employee_email": {"type": "string"},
                        "system_name": {"type": "string"},
                        "role_name": {"type": "string"},
                        "environment": {"type": "string"},
                        "approved_by": {"type": "string"},
                        "jira_key": {"type": "string"},
                    },
                    "required": ["employee_email", "system_name"],
                },
                "handler": _sql_grant_access,
            },
            "sql.commit_expense": {
                "description": "Atomically debit department budget and issue an approved Purchase Order (PO).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "requester_email": {"type": "string"},
                        "department": {"type": "string"},
                        "vendor": {"type": "string"},
                        "description": {"type": "string"},
                        "amount_usd": {"type": "number"},
                        "approved_by": {"type": "string"},
                        "jira_key": {"type": "string"},
                    },
                    "required": ["requester_email", "department", "vendor", "amount_usd"],
                },
                "handler": _sql_commit_expense,
            },
            "sql.query_readonly": {
                "description": "Execute a strictly validated read-only SQL SELECT query against enterprise tables (blocks all DDL/DML).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "max_rows": {"type": "integer", "default": 50},
                    },
                    "required": ["query"],
                },
                "handler": _sql_query_readonly,
            },
        },
    },
}

SLUG_TO_SERVER_NAME = {cfg["slug"]: name for name, cfg in MCP_SERVERS.items()}


def resolve_server_name(server_or_slug: str) -> str:
    if server_or_slug in MCP_SERVERS:
        return server_or_slug
    if server_or_slug in SLUG_TO_SERVER_NAME:
        return SLUG_TO_SERVER_NAME[server_or_slug]
    raise KeyError(f"Unknown MCP server: {server_or_slug}")


def dispatch_mcp_rpc(
    server_or_slug: str,
    rpc_request: dict[str, Any],
    db: Session,
    *,
    actor: str = "mcp-client",
    workflow_run_id: str | None = None,
    auto_commit: bool = True,
) -> dict[str, Any]:
    """Handle a real MCP JSON-RPC 2.0 request for one of the three servers."""
    req_id = rpc_request.get("id")
    jsonrpc_ver = rpc_request.get("jsonrpc")
    method = rpc_request.get("method")
    params = rpc_request.get("params") or {}

    if jsonrpc_ver != "2.0" or not isinstance(method, str):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32600,
                "message": "Invalid JSON-RPC 2.0 Request",
            },
        }

    try:
        server_name = resolve_server_name(server_or_slug)
    except KeyError as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": str(exc)},
        }

    server = MCP_SERVERS[server_name]

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": server["name"],
                    "version": server["version"],
                    "description": server["description"],
                },
            },
        }

    if method == "tools/list":
        tools_payload = [
            {
                "name": tool_name,
                "description": tool_spec["description"],
                "inputSchema": tool_spec["inputSchema"],
            }
            for tool_name, tool_spec in server["tools"].items()
        ]
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": tools_payload},
        }

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not tool_name or tool_name not in server["tools"]:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32602,
                    "message": f"Unknown tool '{tool_name}' on server '{server_name}'",
                },
            }

        handler: ToolHandler = server["tools"][tool_name]["handler"]
        t0 = time.perf_counter()
        try:
            result_data = handler(db, arguments, workflow_run_id)
            duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            append_audit_event(
                db,
                event_type="MCP_TOOL_CALL",
                actor=actor,
                mcp_server=server_name,
                tool_name=tool_name,
                workflow_run_id=workflow_run_id,
                payload={
                    "arguments": arguments,
                    "ok": True,
                    "duration_ms": duration_ms,
                    "result_summary": result_data,
                },
            )
            if auto_commit:
                db.commit()

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result_data, default=str),
                        }
                    ],
                    "structuredContent": result_data,
                    "isError": False,
                    "meta": {
                        "mcp_server": server_name,
                        "tool_name": tool_name,
                        "duration_ms": duration_ms,
                    },
                },
            }
        except PermissionError as exc:
            duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            append_audit_event(
                db,
                event_type="MCP_SECURITY_BLOCK",
                actor=actor,
                mcp_server=server_name,
                tool_name=tool_name,
                workflow_run_id=workflow_run_id,
                payload={
                    "arguments": arguments,
                    "ok": False,
                    "blocked": True,
                    "error": str(exc),
                    "duration_ms": duration_ms,
                },
            )
            if auto_commit:
                db.commit()
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}],
                    "structuredContent": {"ok": False, "blocked": True, "error": str(exc)},
                    "isError": True,
                },
            }
        except Exception as exc:
            duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            append_audit_event(
                db,
                event_type="MCP_TOOL_ERROR",
                actor=actor,
                mcp_server=server_name,
                tool_name=tool_name,
                workflow_run_id=workflow_run_id,
                payload={
                    "arguments": arguments,
                    "ok": False,
                    "error": str(exc),
                    "duration_ms": duration_ms,
                },
            )
            if auto_commit:
                db.commit()
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method '{method}' not supported by MCP server"},
    }


def call_mcp_tool(
    server_or_slug: str,
    tool_name: str,
    arguments: dict[str, Any],
    db: Session,
    *,
    actor: str = "langgraph-opspilot",
    workflow_run_id: str | None = None,
) -> dict[str, Any]:
    """Invoke an MCP server via canonical JSON-RPC 2.0 `tools/call` envelope and return structured result."""
    rpc_req = {
        "jsonrpc": "2.0",
        "id": f"rpc-{uuid.uuid4().hex[:8]}",
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    resp = dispatch_mcp_rpc(
        server_or_slug,
        rpc_req,
        db,
        actor=actor,
        workflow_run_id=workflow_run_id,
        auto_commit=False,
    )
    if "error" in resp:
        raise RuntimeError(f"MCP RPC error ({server_or_slug}/{tool_name}): {resp['error']['message']}")
    result = resp["result"]
    if result.get("isError"):
        structured = result.get("structuredContent") or {}
        raise RuntimeError(structured.get("error", f"MCP tool {tool_name} failed"))
    return result["structuredContent"]


def get_mcp_catalog() -> list[dict[str, Any]]:
    """Return metadata & tool catalog for all 3 mounted MCP servers."""
    catalog = []
    for name, cfg in MCP_SERVERS.items():
        catalog.append(
            {
                "name": name,
                "endpoint": f"/mcp/{cfg['slug']}",
                "protocol_version": MCP_PROTOCOL_VERSION,
                "version": cfg["version"],
                "status": "ONLINE",
                "description": cfg["description"],
                "tools": [
                    {
                        "name": t_name,
                        "description": t_spec["description"],
                        "inputSchema": t_spec["inputSchema"],
                    }
                    for t_name, t_spec in cfg["tools"].items()
                ],
            }
        )
    return catalog
