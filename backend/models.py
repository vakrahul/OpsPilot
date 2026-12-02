"""SQLAlchemy ORM models for OpsPilot enterprise systems, Slack/Jira sync, workflows, and SHA-256 audit log."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# 1. Internal Enterprise SQL Tables
# ---------------------------------------------------------------------------


class Employee(Base):
    __tablename__ = "employees"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(160), unique=True, nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    department: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    role_level: Mapped[str] = mapped_column(String(40), nullable=False, default="IC")
    manager_email: Mapped[str] = mapped_column(String(160), nullable=True)
    manager_name: Mapped[str] = mapped_column(String(120), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class DepartmentBudget(Base):
    __tablename__ = "department_budgets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    department: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    fiscal_quarter: Mapped[str] = mapped_column(String(32), nullable=False, default="FY26-Q4")
    cost_center: Mapped[str] = mapped_column(String(40), nullable=False)
    allocated_usd: Mapped[float] = mapped_column(Float, nullable=False)
    spent_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    remaining_usd: Mapped[float] = mapped_column(Float, nullable=False)
    approver_name: Mapped[str] = mapped_column(String(120), nullable=False)
    approver_email: Mapped[str] = mapped_column(String(160), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class AccessGrant(Base):
    __tablename__ = "access_grants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    grant_code: Mapped[str] = mapped_column(String(40), unique=True, nullable=False, index=True)
    employee_email: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    system_name: Mapped[str] = mapped_column(String(80), nullable=False)
    role_name: Mapped[str] = mapped_column(String(100), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False, default="corp")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    approved_by: Mapped[str] = mapped_column(String(160), nullable=False)
    jira_key: Mapped[str] = mapped_column(String(32), nullable=True)
    workflow_run_id: Mapped[str] = mapped_column(String(64), nullable=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class FinanceApproval(Base):
    __tablename__ = "finance_approvals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    po_number: Mapped[str] = mapped_column(String(40), unique=True, nullable=False, index=True)
    requester_email: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    department: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    vendor: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="APPROVED")
    approved_by: Mapped[str] = mapped_column(String(160), nullable=False)
    jira_key: Mapped[str] = mapped_column(String(32), nullable=True)
    workflow_run_id: Mapped[str] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


# ---------------------------------------------------------------------------
# 2. Simulated / Synced Slack & Jira Enterprise Systems
# ---------------------------------------------------------------------------


class SlackMessage(Base):
    __tablename__ = "slack_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    message_ts: Mapped[str] = mapped_column(String(40), unique=True, nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    sender_name: Mapped[str] = mapped_column(String(120), nullable=False)
    sender_role: Mapped[str] = mapped_column(String(80), nullable=False, default="OpsPilot Agent")
    is_bot: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    message_type: Mapped[str] = mapped_column(String(32), nullable=False, default="message")
    card_title: Mapped[str] = mapped_column(String(200), nullable=True)
    card_metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    approval_status: Mapped[str] = mapped_column(String(32), nullable=False, default="NONE")
    resolved_by: Mapped[str] = mapped_column(String(120), nullable=True)
    resolved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    external_ts: Mapped[str] = mapped_column(String(80), nullable=True)
    workflow_run_id: Mapped[str] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class JiraTicket(Base):
    __tablename__ = "jira_tickets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_key: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    summary: Mapped[str] = mapped_column(String(250), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    ticket_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="OPEN", index=True)
    priority: Mapped[str] = mapped_column(String(32), nullable=False, default="Medium")
    requester_email: Mapped[str] = mapped_column(String(160), nullable=False)
    department: Mapped[str] = mapped_column(String(80), nullable=False, default="Engineering")
    assignee: Mapped[str] = mapped_column(String(120), nullable=False, default="OpsPilot Autonomous Agent")
    amount_usd: Mapped[float] = mapped_column(Float, nullable=True)
    resource_target: Mapped[str] = mapped_column(String(160), nullable=True)
    comments_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    external_key: Mapped[str] = mapped_column(String(64), nullable=True)
    workflow_run_id: Mapped[str] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


# ---------------------------------------------------------------------------
# 3. Workflow Execution & Cryptographic Audit Compliance Tables
# ---------------------------------------------------------------------------


class WorkflowRun(Base):
    __tablename__ = "workflow_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    raw_request: Mapped[str] = mapped_column(Text, nullable=False)
    requester_email: Mapped[str] = mapped_column(String(160), nullable=False)
    source_channel: Mapped[str] = mapped_column(String(64), nullable=False, default="#it-helpdesk")
    ticket_type: Mapped[str] = mapped_column(String(40), nullable=False, default="IT_ACCESS")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="RUNNING", index=True)
    current_node: Mapped[str] = mapped_column(String(64), nullable=False, default="triage_intake")
    risk_level: Mapped[str] = mapped_column(String(24), nullable=False, default="LOW")
    decision: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    jira_key: Mapped[str] = mapped_column(String(32), nullable=True)
    slack_approval_msg_id: Mapped[int] = mapped_column(Integer, nullable=True)
    llm_provider: Mapped[str] = mapped_column(String(40), nullable=False, default="deterministic")
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    node_trace_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    state_snapshot_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    seq: Mapped[int] = mapped_column(Integer, unique=True, nullable=False, index=True)
    timestamp: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(120), nullable=False)
    mcp_server: Mapped[str] = mapped_column(String(64), nullable=False, default="opspilot-engine")
    tool_name: Mapped[str] = mapped_column(String(80), nullable=False, default="system")
    workflow_run_id: Mapped[str] = mapped_column(String(64), nullable=True, index=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    prev_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    entry_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
