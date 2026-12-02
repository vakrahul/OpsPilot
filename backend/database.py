"""Database engine setup, session management, and realistic enterprise seed data."""

from __future__ import annotations

import json
import logging
from typing import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from backend.audit import append_audit_event
from backend.config import PROJECT_ROOT, settings
from backend.models import (
    AccessGrant,
    AuditLog,
    Base,
    DepartmentBudget,
    Employee,
    FinanceApproval,
    JiraTicket,
    SlackMessage,
    WorkflowRun,
)

logger = logging.getLogger("opspilot.database")


def build_engine(database_url: str) -> tuple[Engine, str]:
    """Create SQLAlchemy engine with automatic SQLite fallback if PostgreSQL is unreachable."""
    if database_url.startswith("postgresql"):
        try:
            pg_engine = create_engine(database_url, pool_pre_ping=True, future=True)
            with pg_engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            logger.info("Connected to PostgreSQL backend.")
            return pg_engine, "postgresql"
        except Exception as exc:
            logger.warning(
                "PostgreSQL unavailable (%s). Automatically falling back to local SQLite.",
                exc,
            )
            fallback_path = (PROJECT_ROOT / "ops_pilot.db").resolve().as_posix()
            database_url = f"sqlite:///{fallback_path}"

    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    sqlite_engine = create_engine(database_url, connect_args=connect_args, future=True)
    return sqlite_engine, "sqlite"


engine, ACTIVE_DB_BACKEND = build_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db(target_engine: Engine | None = None, seed: bool = True) -> None:
    """Create tables and seed realistic enterprise baseline data if empty."""
    eng = target_engine or engine
    Base.metadata.create_all(bind=eng)
    if seed:
        factory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
        with factory() as db:
            seed_enterprise_data(db)


def reset_db(db: Session) -> None:
    """Wipe all tables and re-seed fresh enterprise demo data."""
    for model in (
        AuditLog,
        WorkflowRun,
        SlackMessage,
        JiraTicket,
        FinanceApproval,
        AccessGrant,
        DepartmentBudget,
        Employee,
    ):
        db.query(model).delete()
    db.commit()
    seed_enterprise_data(db)


def seed_enterprise_data(db: Session) -> None:
    """Populate realistic Engineering / Finance / IT org chart, budgets, baseline grants, Slack & Jira state."""
    if db.query(Employee).count() > 0:
        return

    employees = [
        Employee(
            email="maya.lin@acme.io",
            full_name="Maya Lin",
            department="Engineering",
            title="Senior Software Engineer",
            role_level="Senior",
            manager_email="alex.rivera@acme.io",
            manager_name="Alex Rivera",
            is_active=True,
        ),
        Employee(
            email="alex.rivera@acme.io",
            full_name="Alex Rivera",
            department="Engineering",
            title="Engineering Manager",
            role_level="Manager",
            manager_email="elena.rostova@acme.io",
            manager_name="Elena Rostova",
            is_active=True,
        ),
        Employee(
            email="priya.nair@acme.io",
            full_name="Priya Nair",
            department="Platform",
            title="Staff SRE",
            role_level="Lead",
            manager_email="marcus.vance@acme.io",
            manager_name="Marcus Vance",
            is_active=True,
        ),
        Employee(
            email="david.chen@acme.io",
            full_name="David Chen",
            department="Finance",
            title="Senior FP&A Analyst",
            role_level="Senior",
            manager_email="sarah.jenkins@acme.io",
            manager_name="Sarah Jenkins",
            is_active=True,
        ),
        Employee(
            email="sarah.jenkins@acme.io",
            full_name="Sarah Jenkins",
            department="Finance",
            title="VP of Finance",
            role_level="VP",
            manager_email="ceo@acme.io",
            manager_name="Jordan Patel",
            is_active=True,
        ),
        Employee(
            email="marcus.vance@acme.io",
            full_name="Marcus Vance",
            department="IT & Security",
            title="Director of Security & IT",
            role_level="Director",
            manager_email="ceo@acme.io",
            manager_name="Jordan Patel",
            is_active=True,
        ),
        Employee(
            email="elena.rostova@acme.io",
            full_name="Elena Rostova",
            department="Product",
            title="VP of Product",
            role_level="VP",
            manager_email="ceo@acme.io",
            manager_name="Jordan Patel",
            is_active=True,
        ),
        Employee(
            email="liam.brooks@acme.io",
            full_name="Liam Brooks",
            department="Marketing",
            title="Growth Marketing Lead",
            role_level="Lead",
            manager_email="elena.rostova@acme.io",
            manager_name="Elena Rostova",
            is_active=True,
        ),
    ]
    db.add_all(employees)

    budgets = [
        DepartmentBudget(
            department="Engineering",
            fiscal_quarter="FY26-Q4",
            cost_center="CC-ENG-410",
            allocated_usd=120000.0,
            spent_usd=42500.0,
            remaining_usd=77500.0,
            approver_name="Sarah Jenkins",
            approver_email="sarah.jenkins@acme.io",
        ),
        DepartmentBudget(
            department="Platform",
            fiscal_quarter="FY26-Q4",
            cost_center="CC-PLT-420",
            allocated_usd=95000.0,
            spent_usd=38000.0,
            remaining_usd=57000.0,
            approver_name="Sarah Jenkins",
            approver_email="sarah.jenkins@acme.io",
        ),
        DepartmentBudget(
            department="Finance",
            fiscal_quarter="FY26-Q4",
            cost_center="CC-FIN-200",
            allocated_usd=60000.0,
            spent_usd=18200.0,
            remaining_usd=41800.0,
            approver_name="Sarah Jenkins",
            approver_email="sarah.jenkins@acme.io",
        ),
        DepartmentBudget(
            department="IT & Security",
            fiscal_quarter="FY26-Q4",
            cost_center="CC-SEC-310",
            allocated_usd=80000.0,
            spent_usd=31000.0,
            remaining_usd=49000.0,
            approver_name="Marcus Vance",
            approver_email="marcus.vance@acme.io",
        ),
        DepartmentBudget(
            department="Product",
            fiscal_quarter="FY26-Q4",
            cost_center="CC-PRD-510",
            allocated_usd=45000.0,
            spent_usd=19500.0,
            remaining_usd=25500.0,
            approver_name="Sarah Jenkins",
            approver_email="sarah.jenkins@acme.io",
        ),
        DepartmentBudget(
            department="Marketing",
            fiscal_quarter="FY26-Q4",
            cost_center="CC-MKT-610",
            allocated_usd=10000.0,
            spent_usd=9600.0,
            remaining_usd=400.0,
            approver_name="Sarah Jenkins",
            approver_email="sarah.jenkins@acme.io",
        ),
    ]
    db.add_all(budgets)

    grants = [
        AccessGrant(
            grant_code="GRT-1001",
            employee_email="maya.lin@acme.io",
            system_name="Okta SSO",
            role_name="Standard Employee",
            environment="corp",
            status="ACTIVE",
            approved_by="OpsPilot Autonomous Policy",
            jira_key="OPS-100",
        ),
        AccessGrant(
            grant_code="GRT-1002",
            employee_email="priya.nair@acme.io",
            system_name="AWS",
            role_name="Staging SRE ReadWrite",
            environment="staging",
            status="ACTIVE",
            approved_by="Marcus Vance",
            jira_key="OPS-100",
        ),
        AccessGrant(
            grant_code="GRT-1003",
            employee_email="david.chen@acme.io",
            system_name="Snowflake",
            role_name="Finance Analyst Read",
            environment="corp",
            status="ACTIVE",
            approved_by="OpsPilot Autonomous Policy",
            jira_key="OPS-100",
        ),
    ]
    db.add_all(grants)

    finance_pos = [
        FinanceApproval(
            po_number="PO-2026-0901",
            requester_email="alex.rivera@acme.io",
            department="Engineering",
            vendor="Linear",
            description="Q4 Engineering Linear team seat renewal",
            amount_usd=960.0,
            status="APPROVED",
            approved_by="OpsPilot Autonomous Policy (<= $1,500)",
            jira_key="OPS-100",
        ),
    ]
    db.add_all(finance_pos)

    baseline_ticket = JiraTicket(
        ticket_key="OPS-100",
        summary="Baseline Enterprise Workspace Provisioning",
        description="Initial Q4 onboarding sync for Okta SSO, Snowflake Finance Analyst Read, and Linear seat renewal.",
        ticket_type="IT_ACCESS",
        status="RESOLVED",
        priority="Low",
        requester_email="alex.rivera@acme.io",
        department="Engineering",
        assignee="OpsPilot Autonomous Agent",
        amount_usd=960.0,
        resource_target="Okta SSO / Linear",
        comments_json=json.dumps(
            [
                {
                    "author": "OpsPilot Agent",
                    "body": "Baseline Q4 enterprise catalog synced and verified against internal SQL records.",
                    "created_at": "2026-12-01T09:00:00+00:00",
                }
            ]
        ),
    )
    db.add(baseline_ticket)

    slack_seed = [
        SlackMessage(
            message_ts="1764580000.000100",
            channel="#it-helpdesk",
            sender_name="OpsPilot",
            sender_role="Autonomous IT & Finance Agent",
            is_bot=True,
            text="OpsPilot is online and connected to `mcp-slack`, `mcp-jira`, and `mcp-sql`. Submit L1 IT access requests or incident tickets here for sub-second autonomous provisioning.",
            message_type="notification",
            approval_status="NONE",
        ),
        SlackMessage(
            message_ts="1764580001.000200",
            channel="#finance-ops",
            sender_name="OpsPilot",
            sender_role="Autonomous IT & Finance Agent",
            is_bot=True,
            text="Finance policy active: within-budget requests `<= $1,500` auto-approve & issue PO immediately. Requests `> $1,500` route to `#ops-approvals` for VP Finance sign-off.",
            message_type="notification",
            approval_status="NONE",
        ),
        SlackMessage(
            message_ts="1764580002.000300",
            channel="#ops-approvals",
            sender_name="OpsPilot",
            sender_role="Governance Gatekeeper",
            is_bot=True,
            text="HITL Governance Channel initialized. Elevated Prod/Admin IAM roles and Finance POs above `$1,500` will appear here as interactive approval cards with full SQL budget & Jira context.",
            message_type="notification",
            approval_status="NONE",
        ),
    ]
    db.add_all(slack_seed)
    db.flush()

    append_audit_event(
        db,
        event_type="SYSTEM_BOOTSTRAP",
        actor="opspilot-system",
        mcp_server="opspilot-engine",
        tool_name="seed_enterprise_data",
        payload={
            "employees_seeded": len(employees),
            "departments_seeded": len(budgets),
            "finance_auto_approve_limit_usd": settings.finance_auto_approve_limit_usd,
            "mcp_servers": ["mcp-slack", "mcp-jira", "mcp-sql"],
        },
    )
    db.commit()
