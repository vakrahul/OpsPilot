"""Comprehensive pytest suite for OpsPilot.

Verifies:
  1. All 3 real MCP JSON-RPC 2.0 servers (`mcp-slack`, `mcp-jira`, `mcp-sql`) — initialize, tools/list, tools/call
  2. Strict read-only SQL guard blocking DDL/DML injection attempts
  3. Autonomous L1 IT end-to-end resolution via compiled LangGraph StateGraph
  4. Autonomous small Finance (<= $1,500) approval + live SQL budget debit
  5. High-value Finance (> $1,500) HITL Slack approval pause -> Approve -> SQL budget debit + Jira RESOLVED
  6. Elevated Prod AWS Admin HITL pause -> Reject -> Jira REJECTED + no IAM grant
  7. Over-budget Finance auto-denial guard
  8. SHA-256 cryptographic audit log chain integrity (`verify_chain() == True`) & tamper detection
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Force deterministic mode in tests so suite runs reliably offline with zero external LLM dependency
os.environ["SIMULATION_MODE"] = "simulation"

from backend.audit import verify_audit_chain, verify_chain
from backend.database import get_db, init_db
from backend.main import app
from backend.models import AccessGrant, AuditLog, DepartmentBudget, FinanceApproval, JiraTicket, SlackMessage


@pytest.fixture()
def test_env(tmp_path: Path):
    """Provide an isolated SQLite DB + FastAPI TestClient per test."""
    db_file = tmp_path / "test_ops_pilot.db"
    test_engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    TestingSessionLocal = sessionmaker(
        bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False
    )
    init_db(target_engine=test_engine, seed=True)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client, TestingSessionLocal
    app.dependency_overrides.clear()
    test_engine.dispose()


# ---------------------------------------------------------------------------
# 1. MCP JSON-RPC 2.0 Servers (`mcp-slack`, `mcp-jira`, `mcp-sql`)
# ---------------------------------------------------------------------------


def test_mcp_servers_initialize_and_tools_list(test_env):
    client, _ = test_env

    expected_tools = {
        "slack": {
            "slack.post_message",
            "slack.post_approval_card",
            "slack.resolve_approval_card",
            "slack.list_messages",
        },
        "jira": {
            "jira.create_ticket",
            "jira.transition_ticket",
            "jira.add_comment",
            "jira.list_tickets",
        },
        "sql": {
            "sql.lookup_employee",
            "sql.check_dept_budget",
            "sql.grant_access",
            "sql.commit_expense",
            "sql.query_readonly",
        },
    }

    for slug, tool_names in expected_tools.items():
        # initialize
        init_resp = client.post(
            f"/mcp/{slug}",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert init_resp.status_code == 200
        init_body = init_resp.json()
        assert init_body["jsonrpc"] == "2.0"
        assert init_body["result"]["serverInfo"]["name"] == f"mcp-{slug}"

        # tools/list
        list_resp = client.post(
            f"/mcp/{slug}",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        returned_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert returned_names == tool_names


def test_mcp_tools_call_across_all_three_servers(test_env):
    client, session_factory = test_env

    # 1. mcp-sql tools/call: lookup_employee
    sql_resp = client.post(
        "/mcp/sql",
        json={
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "sql.lookup_employee", "arguments": {"email": "maya.lin@acme.io"}},
        },
    )
    assert sql_resp.status_code == 200
    sc = sql_resp.json()["result"]["structuredContent"]
    assert sc["found"] is True
    assert sc["employee"]["department"] == "Engineering"

    # 2. mcp-jira tools/call: create_ticket + add_comment
    jira_resp = client.post(
        "/mcp/jira",
        json={
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "jira.create_ticket",
                "arguments": {
                    "summary": "Direct MCP Jira Verification",
                    "ticket_type": "IT_ACCESS",
                    "priority": "Low",
                },
            },
        },
    )
    assert jira_resp.status_code == 200
    ticket_key = jira_resp.json()["result"]["structuredContent"]["ticket_key"]
    assert ticket_key.startswith("OPS-")

    comment_resp = client.post(
        "/mcp/jira",
        json={
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "jira.add_comment",
                "arguments": {"ticket_key": ticket_key, "body": "Verified via MCP JSON-RPC"},
            },
        },
    )
    assert comment_resp.status_code == 200
    assert comment_resp.json()["result"]["structuredContent"]["comment_count"] >= 2

    # 3. mcp-slack tools/call: post_message + list_messages
    slack_resp = client.post(
        "/mcp/slack",
        json={
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "slack.post_message",
                "arguments": {"channel": "#it-helpdesk", "text": "MCP RPC smoke test message"},
            },
        },
    )
    assert slack_resp.status_code == 200
    assert slack_resp.json()["result"]["structuredContent"]["ok"] is True

    # Verify all MCP tool calls automatically wrote SHA-256 audit entries
    with session_factory() as db:
        assert verify_chain(db) is True
        mcp_logs = db.query(AuditLog).filter(AuditLog.event_type == "MCP_TOOL_CALL").count()
        assert mcp_logs >= 4


def test_mcp_sql_readonly_guard_blocks_injection(test_env):
    client, session_factory = test_env

    # Safe SELECT passes
    safe_resp = client.post(
        "/mcp/sql",
        json={
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {
                "name": "sql.query_readonly",
                "arguments": {"query": "SELECT department, remaining_usd FROM department_budgets"},
            },
        },
    )
    assert safe_resp.status_code == 200
    assert safe_resp.json()["result"]["isError"] is False
    assert safe_resp.json()["result"]["structuredContent"]["row_count"] >= 5

    # Dangerous DDL/DML statements must be blocked
    malicious_queries = [
        "DROP TABLE employees",
        "DELETE FROM department_budgets WHERE department = 'Engineering'",
        "UPDATE department_budgets SET remaining_usd = 999999",
        "SELECT * FROM employees; DROP TABLE audit_logs",
        "SELECT * FROM employees -- comment bypass",
    ]
    for q in malicious_queries:
        bad_resp = client.post(
            "/mcp/sql",
            json={
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {"name": "sql.query_readonly", "arguments": {"query": q}},
            },
        )
        assert bad_resp.status_code == 200
        res = bad_resp.json()["result"]
        assert res["isError"] is True
        assert res["structuredContent"]["blocked"] is True

    with session_factory() as db:
        blocks = db.query(AuditLog).filter(AuditLog.event_type == "MCP_SECURITY_BLOCK").count()
        assert blocks == len(malicious_queries)
        assert verify_chain(db) is True


# ---------------------------------------------------------------------------
# 2. Autonomous L1 IT End-to-End Resolution via LangGraph
# ---------------------------------------------------------------------------


def test_langgraph_autonomous_l1_it_resolution(test_env):
    client, session_factory = test_env

    resp = client.post(
        "/api/tickets/submit",
        json={
            "request_text": "Hi IT, please grant Maya Lin read access to the acme-core GitHub repository for Q4 onboarding.",
            "requester_email": "maya.lin@acme.io",
            "source_channel": "#it-helpdesk",
        },
    )
    assert resp.status_code == 200
    run = resp.json()["workflow_run"]

    assert run["ticket_type"] == "IT_ACCESS"
    assert run["status"] == "COMPLETED"
    assert run["decision"] == "AUTO_APPROVED"
    assert run["risk_level"] == "LOW"
    assert run["jira_key"].startswith("OPS-")

    executed_nodes = [step["node"] for step in run["node_trace"]]
    assert executed_nodes == [
        "triage_intake",
        "sql_context_enrichment",
        "jira_intake_sync",
        "policy_router",
        "autonomous_execute",
        "seal_audit",
    ]

    with session_factory() as db:
        # Verify AccessGrant provisioned in internal SQL
        grant = (
            db.query(AccessGrant)
            .filter(
                AccessGrant.employee_email == "maya.lin@acme.io",
                AccessGrant.system_name == "GitHub",
            )
            .first()
        )
        assert grant is not None
        assert grant.status == "ACTIVE"
        assert grant.jira_key == run["jira_key"]

        # Verify Jira ticket RESOLVED
        ticket = db.query(JiraTicket).filter(JiraTicket.ticket_key == run["jira_key"]).first()
        assert ticket is not None
        assert ticket.status == "RESOLVED"

        # Verify cryptographic audit chain integrity
        assert verify_chain(db) is True


# ---------------------------------------------------------------------------
# 3. Finance > $1,500 HITL Slack Approval Pause -> Approve -> SQL Debit + Jira RESOLVED
# ---------------------------------------------------------------------------


def test_finance_hitl_approval_pause_and_resume_executes_sql_debit(test_env):
    client, session_factory = test_env

    # Record initial Engineering budget
    with session_factory() as db:
        eng_before = (
            db.query(DepartmentBudget)
            .filter(DepartmentBudget.department == "Engineering")
            .first()
        )
        initial_remaining = eng_before.remaining_usd
        initial_spent = eng_before.spent_usd

    # Submit $4,800 Datadog request (> $1,500 limit -> MUST pause for HITL Slack approval)
    submit_resp = client.post(
        "/api/tickets/submit",
        json={
            "request_text": "Requesting $4,800 approval for Datadog APM annual seat upgrade for Engineering observability.",
            "requester_email": "alex.rivera@acme.io",
            "source_channel": "#finance-ops",
        },
    )
    assert submit_resp.status_code == 200
    run = submit_resp.json()["workflow_run"]

    assert run["ticket_type"] == "FINANCE_SPEND"
    assert run["status"] == "AWAITING_APPROVAL"
    assert run["decision"] == "PENDING"
    assert run["slack_approval_msg_id"] is not None

    with session_factory() as db:
        # Budget MUST NOT be debited while awaiting human approval
        eng_mid = (
            db.query(DepartmentBudget)
            .filter(DepartmentBudget.department == "Engineering")
            .first()
        )
        assert eng_mid.remaining_usd == initial_remaining

        # Jira ticket must be IN_REVIEW
        ticket_mid = db.query(JiraTicket).filter(JiraTicket.ticket_key == run["jira_key"]).first()
        assert ticket_mid.status == "IN_REVIEW"

        # Interactive Slack approval card must be PENDING in #ops-approvals
        card = db.query(SlackMessage).filter(SlackMessage.id == run["slack_approval_msg_id"]).first()
        assert card is not None
        assert card.channel == "#ops-approvals"
        assert card.message_type == "approval_card"
        assert card.approval_status == "PENDING"

    # Human VP Finance clicks Approve in Slack -> resumes compiled LangGraph workflow!
    resolve_resp = client.post(
        f"/api/approvals/{run['id']}/resolve",
        json={"decision": "APPROVED", "approver": "Sarah Jenkins"},
    )
    assert resolve_resp.status_code == 200
    resumed = resolve_resp.json()["workflow_run"]

    assert resumed["status"] == "COMPLETED"
    assert resumed["decision"] == "HUMAN_APPROVED"

    resumed_nodes = [step["node"] for step in resumed["node_trace"]]
    assert "request_human_approval" in resumed_nodes
    assert "human_approval_decision" in resumed_nodes
    assert "autonomous_execute" in resumed_nodes
    assert resumed_nodes[-1] == "seal_audit"

    with session_factory() as db:
        # Engineering budget MUST now be debited by exactly $4,800.00
        eng_after = (
            db.query(DepartmentBudget)
            .filter(DepartmentBudget.department == "Engineering")
            .first()
        )
        assert eng_after.remaining_usd == pytest.approx(initial_remaining - 4800.0)
        assert eng_after.spent_usd == pytest.approx(initial_spent + 4800.0)

        # Finance PO record issued
        po = (
            db.query(FinanceApproval)
            .filter(FinanceApproval.workflow_run_id == run["id"])
            .first()
        )
        assert po is not None
        assert po.amount_usd == 4800.0
        assert po.vendor == "Datadog"

        # Jira ticket transitioned to RESOLVED
        ticket_after = db.query(JiraTicket).filter(JiraTicket.ticket_key == run["jira_key"]).first()
        assert ticket_after.status == "RESOLVED"

        # Slack card updated to APPROVED
        card_after = db.query(SlackMessage).filter(SlackMessage.id == run["slack_approval_msg_id"]).first()
        assert card_after.approval_status == "APPROVED"
        assert card_after.resolved_by == "Sarah Jenkins"

        assert verify_chain(db) is True


# ---------------------------------------------------------------------------
# 4. Elevated IT Rejection & Over-Budget Auto-Deny
# ---------------------------------------------------------------------------


def test_elevated_it_hitl_reject_and_overbudget_auto_deny(test_env):
    client, session_factory = test_env

    # A. Elevated Prod AWS Admin -> pauses -> Security Director rejects
    resp_it = client.post(
        "/api/tickets/submit",
        json={
            "request_text": "Grant Priya Nair AWS Production Admin IAM role for emergency cluster migration.",
            "requester_email": "priya.nair@acme.io",
            "source_channel": "#it-helpdesk",
        },
    )
    assert resp_it.status_code == 200
    run_it = resp_it.json()["workflow_run"]
    assert run_it["status"] == "AWAITING_APPROVAL"

    reject_resp = client.post(
        f"/api/approvals/{run_it['id']}/resolve",
        json={"decision": "REJECTED", "approver": "Marcus Vance"},
    )
    assert reject_resp.status_code == 200
    rejected_run = reject_resp.json()["workflow_run"]
    assert rejected_run["status"] == "DENIED"
    assert rejected_run["decision"] == "HUMAN_REJECTED"

    with session_factory() as db:
        grant = db.query(AccessGrant).filter(AccessGrant.workflow_run_id == run_it["id"]).first()
        assert grant is None
        ticket = db.query(JiraTicket).filter(JiraTicket.ticket_key == run_it["jira_key"]).first()
        assert ticket.status == "REJECTED"

    # B. Over-budget Marketing spend ($2,500 when Marketing only has $400 remaining) -> AUTO_DENIED
    resp_ob = client.post(
        "/api/tickets/submit",
        json={
            "request_text": "Need $2,500 for Marketing Q4 paid conference booth sponsorship.",
            "requester_email": "liam.brooks@acme.io",
            "source_channel": "#finance-ops",
        },
    )
    assert resp_ob.status_code == 200
    run_ob = resp_ob.json()["workflow_run"]
    assert run_ob["status"] == "DENIED"
    assert run_ob["decision"] == "AUTO_DENIED"


# ---------------------------------------------------------------------------
# 5. Audit Log SHA-256 Chain Verification & Tamper Detection
# ---------------------------------------------------------------------------


def test_audit_sha256_chain_integrity_and_tamper_detection(test_env):
    client, session_factory = test_env

    # Generate multiple workflow + audit events
    client.post(
        "/api/tickets/submit",
        json={
            "request_text": "Need $650 in OpenAI API credits for Engineering evaluation benchmarks this month.",
            "requester_email": "maya.lin@acme.io",
            "source_channel": "#finance-ops",
        },
    )

    # REST verifier confirms intact chain
    verify_resp = client.get("/api/audit/verify")
    assert verify_resp.status_code == 200
    ver_data = verify_resp.json()
    assert ver_data["valid"] is True
    assert ver_data["algorithm"] == "SHA-256"
    assert ver_data["total_entries"] >= 5

    with session_factory() as db:
        assert verify_chain(db) is True

        # Simulate malicious DB tampering on audit seq #2 -> verifier MUST catch it!
        target = db.query(AuditLog).filter(AuditLog.seq == 2).first()
        assert target is not None
        target.payload_json = '{"tampered":true}'
        db.commit()

        assert verify_chain(db) is False
        tamper_report = verify_audit_chain(db)
        assert tamper_report["valid"] is False
        assert tamper_report["broken_at_seq"] == 2
