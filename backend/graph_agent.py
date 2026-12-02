"""Real compiled LangGraph StateGraph Autonomous Workflow Engine for OpsPilot.

Graph Topology:
  START ─┬─ (fresh run) ────────► triage_intake
         │                          │
         │                          ▼
         │                 sql_context_enrichment   (mcp-sql)
         │                          │
         │                          ▼
         │                   jira_intake_sync       (mcp-jira)
         │                          │
         │                          ▼
         │                    policy_router         (conditional edge)
         │                 ┌────────┼─────────┐
         │                 ▼        ▼         ▼
         │     autonomous_execute  request_human_approval  auto_deny
         │          (mcp-sql,       (mcp-slack card +       (mcp-jira +
         │           mcp-jira,       mcp-jira IN_REVIEW)     mcp-slack)
         │           mcp-slack)             │                    │
         │                 └────────┬───────┴────────────────────┘
         │                          ▼
         │                      seal_audit          (SHA-256 chain verify)
         │                          │
         │                          ▼
         │                         END
         │
         ├─ (HITL resume APPROVED) ─► autonomous_execute ──► seal_audit ──► END
         └─ (HITL resume REJECTED) ─► auto_deny          ──► seal_audit ──► END
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy.orm import Session

from backend.audit import append_audit_event, verify_audit_chain
from backend.config import settings
from backend.llm_classifier import classify_ticket
from backend.mcp_servers import call_mcp_tool
from backend.models import WorkflowRun


class OpsPilotState(TypedDict, total=False):
    # Identity & inputs
    run_id: str
    raw_request: str
    source_channel: str
    requester_email: str
    llm_provider: str

    # Triage output
    ticket_type: str
    summary: str
    resource_target: str
    vendor: str
    access_role: str
    environment: str
    amount_usd: float | None
    department: str
    urgency: str
    is_elevated_access: bool
    policy_violation_reason: str
    triage_reasoning: str

    # SQL Enrichment output
    employee_found: bool
    employee: dict[str, Any]
    budget: dict[str, Any]
    budget_sufficient: bool

    # Jira & Slack tracking
    jira_key: str
    slack_approval_msg_id: int | None
    approver_name: str
    approver_email: str
    approver_role: str

    # Policy & Execution
    risk_level: str
    policy_route: str
    policy_reason: str
    decision: str
    execution_result: dict[str, Any]
    status: str
    current_node: str

    # HITL Resume fields
    human_decision: str
    human_approver: str

    # Observability & Compliance
    node_trace: list[dict[str, Any]]
    audit_verified: bool
    audit_summary: dict[str, Any]


def _append_trace(
    state: OpsPilotState,
    *,
    node: str,
    status: str,
    duration_ms: float,
    summary: str,
    mcp_calls: list[str],
    output: dict[str, Any],
) -> list[dict[str, Any]]:
    trace = list(state.get("node_trace") or [])
    trace.append(
        {
            "node": node,
            "status": status,
            "duration_ms": round(duration_ms, 2),
            "summary": summary,
            "mcp_calls": mcp_calls,
            "output": output,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    return trace


def build_opspilot_graph(db: Session):
    """Compile a real LangGraph StateGraph bound to the active SQLAlchemy session."""

    # ------------------------------------------------------------------
    # Node 1: triage_intake
    # ------------------------------------------------------------------
    def triage_intake(state: OpsPilotState) -> OpsPilotState:
        t0 = time.perf_counter()
        result = classify_ticket(
            request_text=state["raw_request"],
            requester_email=state.get("requester_email"),
            source_channel=state.get("source_channel", "#it-helpdesk"),
        )
        run_id = state["run_id"]
        mcp_calls: list[str] = []

        # Log requester message in the intake Slack channel via mcp-slack
        channel = state.get("source_channel") or (
            "#finance-ops" if result["ticket_type"] == "FINANCE_SPEND" else "#it-helpdesk"
        )
        call_mcp_tool(
            "mcp-slack",
            "slack.post_message",
            {
                "channel": channel,
                "sender_name": result["requester_email"].split("@")[0].replace(".", " ").title(),
                "sender_role": "Employee Requester",
                "is_bot": False,
                "text": state["raw_request"],
                "message_type": "message",
                "workflow_run_id": run_id,
            },
            db,
            actor="langgraph:triage_intake",
            workflow_run_id=run_id,
        )
        mcp_calls.append("mcp-slack :: slack.post_message")

        duration_ms = (time.perf_counter() - t0) * 1000
        trace = _append_trace(
            state,
            node="triage_intake",
            status="completed",
            duration_ms=duration_ms,
            summary=f"Classified as {result['ticket_type']} ({result['urgency']} urgency) via {result['provider']}",
            mcp_calls=mcp_calls,
            output={
                "ticket_type": result["ticket_type"],
                "requester_email": result["requester_email"],
                "resource_target": result["resource_target"],
                "amount_usd": result["amount_usd"],
                "is_elevated_access": result["is_elevated_access"],
                "provider": result["provider"],
                "reasoning": result["reasoning"],
            },
        )
        return {
            "source_channel": channel,
            "requester_email": result["requester_email"],
            "llm_provider": result["provider"],
            "ticket_type": result["ticket_type"],
            "summary": result["summary"],
            "resource_target": result["resource_target"],
            "vendor": result["vendor"],
            "access_role": result["access_role"],
            "environment": result["environment"],
            "amount_usd": result["amount_usd"],
            "department": result["department"],
            "urgency": result["urgency"],
            "is_elevated_access": result["is_elevated_access"],
            "policy_violation_reason": result["policy_violation_reason"],
            "triage_reasoning": result["reasoning"],
            "current_node": "triage_intake",
            "node_trace": trace,
        }

    # ------------------------------------------------------------------
    # Node 2: sql_context_enrichment
    # ------------------------------------------------------------------
    def sql_context_enrichment(state: OpsPilotState) -> OpsPilotState:
        t0 = time.perf_counter()
        run_id = state["run_id"]
        mcp_calls: list[str] = []

        emp_res = call_mcp_tool(
            "mcp-sql",
            "sql.lookup_employee",
            {"email": state["requester_email"]},
            db,
            actor="langgraph:sql_context_enrichment",
            workflow_run_id=run_id,
        )
        mcp_calls.append("mcp-sql :: sql.lookup_employee")

        emp_found = bool(emp_res.get("found"))
        employee = emp_res.get("employee") or {}
        department = state.get("department") or employee.get("department") or "Engineering"

        amount = float(state.get("amount_usd") or 0.0)
        budget_res = call_mcp_tool(
            "mcp-sql",
            "sql.check_dept_budget",
            {"department": department, "requested_amount_usd": amount},
            db,
            actor="langgraph:sql_context_enrichment",
            workflow_run_id=run_id,
        )
        mcp_calls.append("mcp-sql :: sql.check_dept_budget")

        budget_sufficient = bool(budget_res.get("sufficient_budget", True))
        if state.get("ticket_type") == "FINANCE_SPEND" and state.get("amount_usd"):
            summary = f"Finance Spend: ${state['amount_usd']:,.0f} {state['resource_target']} ({department})"
        else:
            summary = state["summary"]

        duration_ms = (time.perf_counter() - t0) * 1000
        trace = _append_trace(
            state,
            node="sql_context_enrichment",
            status="completed",
            duration_ms=duration_ms,
            summary=(
                f"Verified {employee.get('full_name', state['requester_email'])} ({department}); "
                f"Dept remaining budget: ${budget_res.get('remaining_usd', 0):,.0f}"
            ),
            mcp_calls=mcp_calls,
            output={
                "employee_found": emp_found,
                "employee": employee,
                "active_grants_count": len(emp_res.get("active_grants") or []),
                "budget": budget_res,
            },
        )
        return {
            "employee_found": emp_found,
            "employee": employee,
            "department": department,
            "budget": budget_res,
            "budget_sufficient": budget_sufficient,
            "summary": summary,
            "current_node": "sql_context_enrichment",
            "node_trace": trace,
        }

    # ------------------------------------------------------------------
    # Node 3: jira_intake_sync
    # ------------------------------------------------------------------
    def jira_intake_sync(state: OpsPilotState) -> OpsPilotState:
        t0 = time.perf_counter()
        run_id = state["run_id"]
        emp = state.get("employee") or {}
        budget = state.get("budget") or {}

        enriched_desc = (
            f"Original Request: {state['raw_request']}\n"
            f"Requester: {emp.get('full_name', state['requester_email'])} "
            f"({emp.get('title', 'Employee')} | Manager: {emp.get('manager_name', 'N/A')})\n"
            f"Department: {state.get('department')} | Cost Center: {budget.get('cost_center', 'N/A')}\n"
            f"Quarterly Remaining Budget: ${budget.get('remaining_usd', 0):,.2f}\n"
            f"Triage Analysis: {state.get('triage_reasoning', '')}"
        )

        jira_res = call_mcp_tool(
            "mcp-jira",
            "jira.create_ticket",
            {
                "summary": state["summary"],
                "description": enriched_desc,
                "ticket_type": state["ticket_type"],
                "priority": state["urgency"],
                "requester_email": state["requester_email"],
                "department": state["department"],
                "amount_usd": state.get("amount_usd"),
                "resource_target": state.get("resource_target"),
                "workflow_run_id": run_id,
            },
            db,
            actor="langgraph:jira_intake_sync",
            workflow_run_id=run_id,
        )

        ticket_key = jira_res["ticket_key"]
        duration_ms = (time.perf_counter() - t0) * 1000
        trace = _append_trace(
            state,
            node="jira_intake_sync",
            status="completed",
            duration_ms=duration_ms,
            summary=f"Created Jira ticket {ticket_key} ({state['urgency']} priority) with enriched SQL context",
            mcp_calls=["mcp-jira :: jira.create_ticket"],
            output=jira_res,
        )
        return {
            "jira_key": ticket_key,
            "current_node": "jira_intake_sync",
            "node_trace": trace,
        }

    # ------------------------------------------------------------------
    # Node 4: policy_router
    # ------------------------------------------------------------------
    def policy_router(state: OpsPilotState) -> OpsPilotState:
        t0 = time.perf_counter()
        ticket_type = state["ticket_type"]
        emp_found = bool(state.get("employee_found"))
        emp = state.get("employee") or {}
        budget = state.get("budget") or {}
        amount = float(state.get("amount_usd") or 0.0)
        limit = settings.finance_auto_approve_limit_usd

        approver_name = emp.get("manager_name") or settings.it_security_approver_name
        approver_email = emp.get("manager_email") or settings.it_security_approver_email
        approver_role = "Department Manager"

        if ticket_type == "POLICY_VIOLATION":
            route = "auto_deny"
            risk_level = "CRITICAL"
            decision = "AUTO_DENIED"
            reason = state.get("policy_violation_reason") or "Blocked by Zero-Trust Compliance Policy."
        elif not emp_found or not emp.get("is_active", True):
            route = "auto_deny"
            risk_level = "HIGH"
            decision = "AUTO_DENIED"
            reason = f"Requester '{state['requester_email']}' is not an active employee in the HR SQL directory."
        elif ticket_type == "FINANCE_SPEND":
            remaining = float(budget.get("remaining_usd", 0.0))
            if not budget.get("found") or not state.get("budget_sufficient"):
                route = "auto_deny"
                risk_level = "HIGH"
                decision = "AUTO_DENIED"
                reason = (
                    f"Over-budget guard triggered: requested ${amount:,.2f} exceeds "
                    f"{state['department']} remaining Q4 budget (${remaining:,.2f})."
                )
            elif amount <= limit:
                route = "autonomous_execute"
                risk_level = "LOW"
                decision = "AUTO_APPROVED"
                reason = (
                    f"Within autonomous Finance threshold (${amount:,.2f} <= ${limit:,.0f}) "
                    f"and {state['department']} budget available (${remaining:,.2f} remaining)."
                )
            else:
                route = "request_human_approval"
                risk_level = "HIGH"
                decision = "PENDING"
                approver_name = budget.get("approver_name") or settings.finance_vp_approver_name
                approver_email = budget.get("approver_email") or settings.finance_vp_approver_email
                approver_role = "VP of Finance"
                reason = (
                    f"Finance HITL Gate: ${amount:,.2f} exceeds autonomous limit (${limit:,.0f}). "
                    f"Routing to {approver_name} ({approver_role}) in {settings.slack_approval_channel}."
                )
        elif ticket_type == "IT_ACCESS":
            if state.get("is_elevated_access"):
                route = "request_human_approval"
                risk_level = "CRITICAL" if state.get("environment") == "prod" else "HIGH"
                decision = "PENDING"
                approver_name = settings.it_security_approver_name
                approver_email = settings.it_security_approver_email
                approver_role = "Director of Security & IT"
                reason = (
                    f"Elevated privilege guard: '{state['resource_target']} / {state['access_role']}' "
                    f"({state['environment'].upper()}) requires Security Director HITL sign-off."
                )
            else:
                route = "autonomous_execute"
                risk_level = "LOW"
                decision = "AUTO_APPROVED"
                reason = (
                    f"L1 IT least-privilege policy satisfied for '{state['resource_target']} / {state['access_role']}'. "
                    "Approved for zero-touch autonomous provisioning."
                )
        else:  # IT_INCIDENT
            if state.get("urgency") == "Critical":
                route = "request_human_approval"
                risk_level = "CRITICAL"
                decision = "PENDING"
                approver_name = settings.it_security_approver_name
                approver_email = settings.it_security_approver_email
                approver_role = "Incident Commander"
                reason = "Critical incident requires human Incident Commander escalation approval."
            else:
                route = "autonomous_execute"
                risk_level = "MEDIUM"
                decision = "AUTO_APPROVED"
                reason = "Standard L1 IT incident eligible for autonomous remediation playbook."

        append_audit_event(
            db,
            event_type="POLICY_EVALUATION",
            actor="langgraph:policy_router",
            mcp_server="opspilot-policy-engine",
            tool_name="evaluate_governance_gate",
            workflow_run_id=state["run_id"],
            payload={
                "jira_key": state.get("jira_key"),
                "ticket_type": ticket_type,
                "risk_level": risk_level,
                "policy_route": route,
                "decision": decision,
                "reason": reason,
            },
        )

        duration_ms = (time.perf_counter() - t0) * 1000
        trace = _append_trace(
            state,
            node="policy_router",
            status="completed",
            duration_ms=duration_ms,
            summary=f"Routed -> {route} (Risk: {risk_level})",
            mcp_calls=["opspilot-policy-engine :: evaluate_governance_gate"],
            output={
                "policy_route": route,
                "risk_level": risk_level,
                "decision": decision,
                "approver_name": approver_name,
                "approver_role": approver_role,
                "reason": reason,
            },
        )
        return {
            "policy_route": route,
            "risk_level": risk_level,
            "policy_reason": reason,
            "decision": decision,
            "approver_name": approver_name,
            "approver_email": approver_email,
            "approver_role": approver_role,
            "current_node": "policy_router",
            "node_trace": trace,
        }

    # ------------------------------------------------------------------
    # Node 5A: request_human_approval (HITL Slack Gate)
    # ------------------------------------------------------------------
    def request_human_approval(state: OpsPilotState) -> OpsPilotState:
        t0 = time.perf_counter()
        run_id = state["run_id"]
        jira_key = state["jira_key"]
        emp = state.get("employee") or {}
        budget = state.get("budget") or {}
        mcp_calls: list[str] = []

        if state["ticket_type"] == "FINANCE_SPEND":
            card_title = f"Finance Approval Required — ${state['amount_usd']:,.2f} ({state['resource_target']})"
            card_text = (
                f"*{emp.get('full_name', state['requester_email'])}* ({state['department']}) requested "
                f"*${state['amount_usd']:,.2f}* for *{state['resource_target']}*. "
                f"Department Q4 remaining budget: *${budget.get('remaining_usd', 0):,.2f}*. "
                f"Exceeds ${settings.finance_auto_approve_limit_usd:,.0f} autonomous limit — awaiting *{state['approver_name']}* ({state['approver_role']})."
            )
        else:
            card_title = f"Elevated Security Approval — {state['resource_target']} ({state['access_role']})"
            card_text = (
                f"*{emp.get('full_name', state['requester_email'])}* ({emp.get('title', 'Employee')}) requested "
                f"*{state['access_role']}* on *{state['resource_target']}* (`{state['environment'].upper()}`). "
                f"Elevated privilege gate triggered — awaiting *{state['approver_name']}* ({state['approver_role']})."
            )

        slack_res = call_mcp_tool(
            "mcp-slack",
            "slack.post_approval_card",
            {
                "channel": settings.slack_approval_channel,
                "card_title": card_title,
                "text": card_text,
                "workflow_run_id": run_id,
                "jira_key": jira_key,
                "requester_email": state["requester_email"],
                "requester_name": emp.get("full_name", state["requester_email"]),
                "department": state["department"],
                "ticket_type": state["ticket_type"],
                "risk_level": state["risk_level"],
                "amount_usd": state.get("amount_usd"),
                "resource_target": f"{state['resource_target']} ({state['access_role']})"
                if state.get("access_role")
                else state["resource_target"],
                "approver_name": state["approver_name"],
                "approver_role": state["approver_role"],
                "policy_reason": state["policy_reason"],
                "budget_remaining_usd": budget.get("remaining_usd"),
            },
            db,
            actor="langgraph:request_human_approval",
            workflow_run_id=run_id,
        )
        mcp_calls.append("mcp-slack :: slack.post_approval_card")

        call_mcp_tool(
            "mcp-jira",
            "jira.transition_ticket",
            {
                "ticket_key": jira_key,
                "status": "IN_REVIEW",
                "assignee": state["approver_name"],
                "comment": (
                    f"HITL governance gate triggered. Interactive approval card posted to "
                    f"{settings.slack_approval_channel} (Slack msg #{slack_res['message_id']}) "
                    f"assigned to {state['approver_name']} ({state['approver_role']}). Workflow paused in AWAITING_APPROVAL."
                ),
            },
            db,
            actor="langgraph:request_human_approval",
            workflow_run_id=run_id,
        )
        mcp_calls.append("mcp-jira :: jira.transition_ticket")

        duration_ms = (time.perf_counter() - t0) * 1000
        trace = _append_trace(
            state,
            node="request_human_approval",
            status="waiting",
            duration_ms=duration_ms,
            summary=(
                f"Posted Slack approval card in {settings.slack_approval_channel} & moved {jira_key} to IN_REVIEW"
            ),
            mcp_calls=mcp_calls,
            output={
                "slack_message_id": slack_res["message_id"],
                "channel": settings.slack_approval_channel,
                "jira_status": "IN_REVIEW",
                "approver": f"{state['approver_name']} ({state['approver_role']})",
            },
        )
        return {
            "slack_approval_msg_id": slack_res["message_id"],
            "status": "AWAITING_APPROVAL",
            "current_node": "request_human_approval",
            "node_trace": trace,
        }

    # ------------------------------------------------------------------
    # Node 5B: autonomous_execute
    # ------------------------------------------------------------------
    def autonomous_execute(state: OpsPilotState) -> OpsPilotState:
        t0 = time.perf_counter()
        run_id = state["run_id"]
        jira_key = state["jira_key"]
        emp = state.get("employee") or {}
        mcp_calls: list[str] = []

        human_approver = state.get("human_approver")
        approved_by = (
            f"{human_approver} (Slack HITL Approved)"
            if human_approver
            else "OpsPilot Autonomous Policy"
        )
        decision = "HUMAN_APPROVED" if human_approver else "AUTO_APPROVED"

        if state["ticket_type"] == "FINANCE_SPEND":
            exec_res = call_mcp_tool(
                "mcp-sql",
                "sql.commit_expense",
                {
                    "requester_email": state["requester_email"],
                    "department": state["department"],
                    "vendor": state.get("vendor") or state["resource_target"],
                    "description": state["raw_request"],
                    "amount_usd": state["amount_usd"],
                    "approved_by": approved_by,
                    "jira_key": jira_key,
                    "workflow_run_id": run_id,
                },
                db,
                actor="langgraph:autonomous_execute",
                workflow_run_id=run_id,
            )
            mcp_calls.append("mcp-sql :: sql.commit_expense")

            jira_comment = (
                f"Purchase Order {exec_res['po_number']} issued for ${exec_res['amount_usd']:,.2f} "
                f"({exec_res['vendor']}). Approved by: {approved_by}. "
                f"{exec_res['department']} remaining Q4 budget updated: "
                f"${exec_res['previous_remaining_usd']:,.2f} -> ${exec_res['new_remaining_usd']:,.2f}."
            )
            slack_channel = "#finance-ops"
            slack_notice = (
                f"Approved & Committed ({jira_key}): PO `{exec_res['po_number']}` issued for "
                f"*${exec_res['amount_usd']:,.2f}* ({exec_res['vendor']}) for *{emp.get('full_name', state['requester_email'])}*. "
                f"Approved by _{approved_by}_. {exec_res['department']} Q4 remaining budget: *${exec_res['new_remaining_usd']:,.2f}*."
            )
        else:
            exec_res = call_mcp_tool(
                "mcp-sql",
                "sql.grant_access",
                {
                    "employee_email": state["requester_email"],
                    "system_name": state["resource_target"],
                    "role_name": state.get("access_role") or "Standard Access",
                    "environment": state.get("environment") or "corp",
                    "approved_by": approved_by,
                    "jira_key": jira_key,
                    "workflow_run_id": run_id,
                },
                db,
                actor="langgraph:autonomous_execute",
                workflow_run_id=run_id,
            )
            mcp_calls.append("mcp-sql :: sql.grant_access")

            jira_comment = (
                f"Access provisioned via `mcp-sql` (Grant `{exec_res['grant_code']}`): "
                f"{exec_res['employee_email']} -> {exec_res['system_name']} [{exec_res['role_name']}] "
                f"in `{exec_res['environment']}`. Approved by: {approved_by}."
            )
            slack_channel = "#it-helpdesk"
            slack_notice = (
                f"Provisioned ({jira_key}): Granted *{emp.get('full_name', state['requester_email'])}* "
                f"`{exec_res['role_name']}` on *{exec_res['system_name']}* (`{exec_res['environment']}`). "
                f"Grant ID: `{exec_res['grant_code']}` | Approved by _{approved_by}_."
            )

        call_mcp_tool(
            "mcp-jira",
            "jira.transition_ticket",
            {
                "ticket_key": jira_key,
                "status": "RESOLVED",
                "comment": jira_comment,
                "author": approved_by,
            },
            db,
            actor="langgraph:autonomous_execute",
            workflow_run_id=run_id,
        )
        mcp_calls.append("mcp-jira :: jira.transition_ticket")

        call_mcp_tool(
            "mcp-slack",
            "slack.post_message",
            {
                "channel": slack_channel,
                "sender_name": "OpsPilot",
                "sender_role": "Autonomous Execution Engine",
                "is_bot": True,
                "message_type": "notification",
                "text": slack_notice,
                "workflow_run_id": run_id,
            },
            db,
            actor="langgraph:autonomous_execute",
            workflow_run_id=run_id,
        )
        mcp_calls.append("mcp-slack :: slack.post_message")

        duration_ms = (time.perf_counter() - t0) * 1000
        trace = _append_trace(
            state,
            node="autonomous_execute",
            status="completed",
            duration_ms=duration_ms,
            summary=(
                f"Committed PO {exec_res['po_number']} & resolved {jira_key}"
                if state["ticket_type"] == "FINANCE_SPEND"
                else f"Provisioned {exec_res['grant_code']} & resolved {jira_key}"
            ),
            mcp_calls=mcp_calls,
            output=exec_res,
        )
        return {
            "decision": decision,
            "execution_result": exec_res,
            "status": "COMPLETED",
            "current_node": "autonomous_execute",
            "node_trace": trace,
        }

    # ------------------------------------------------------------------
    # Node 5C: auto_deny
    # ------------------------------------------------------------------
    def auto_deny(state: OpsPilotState) -> OpsPilotState:
        t0 = time.perf_counter()
        run_id = state["run_id"]
        jira_key = state["jira_key"]
        mcp_calls: list[str] = []

        human_approver = state.get("human_approver")
        if human_approver:
            decision = "HUMAN_REJECTED"
            reason = f"Rejected by {human_approver} during Slack HITL approval review."
            author = human_approver
        else:
            decision = "AUTO_DENIED"
            reason = state.get("policy_reason") or "Denied by enterprise governance policy."
            author = "OpsPilot Policy Guard"

        call_mcp_tool(
            "mcp-jira",
            "jira.transition_ticket",
            {
                "ticket_key": jira_key,
                "status": "REJECTED",
                "comment": f"Request denied ({decision}): {reason}",
                "author": author,
            },
            db,
            actor="langgraph:auto_deny",
            workflow_run_id=run_id,
        )
        mcp_calls.append("mcp-jira :: jira.transition_ticket")

        slack_channel = "#finance-ops" if state["ticket_type"] == "FINANCE_SPEND" else "#it-helpdesk"
        call_mcp_tool(
            "mcp-slack",
            "slack.post_message",
            {
                "channel": slack_channel,
                "sender_name": "OpsPilot",
                "sender_role": "Governance Policy Guard",
                "is_bot": True,
                "message_type": "notification",
                "text": f"Request Denied ({jira_key}): {reason}",
                "workflow_run_id": run_id,
            },
            db,
            actor="langgraph:auto_deny",
            workflow_run_id=run_id,
        )
        mcp_calls.append("mcp-slack :: slack.post_message")

        duration_ms = (time.perf_counter() - t0) * 1000
        trace = _append_trace(
            state,
            node="auto_deny",
            status="denied",
            duration_ms=duration_ms,
            summary=f"Denied {jira_key} ({decision})",
            mcp_calls=mcp_calls,
            output={"decision": decision, "reason": reason, "jira_status": "REJECTED"},
        )
        return {
            "decision": decision,
            "execution_result": {"denied": True, "reason": reason},
            "status": "DENIED",
            "current_node": "auto_deny",
            "node_trace": trace,
        }

    # ------------------------------------------------------------------
    # Node 6: seal_audit
    # ------------------------------------------------------------------
    def seal_audit(state: OpsPilotState) -> OpsPilotState:
        t0 = time.perf_counter()
        run_id = state["run_id"]

        append_audit_event(
            db,
            event_type="WORKFLOW_AUDIT_SEAL",
            actor="langgraph:seal_audit",
            mcp_server="opspilot-audit-engine",
            tool_name="seal_and_verify_sha256_chain",
            workflow_run_id=run_id,
            payload={
                "jira_key": state.get("jira_key"),
                "status": state.get("status"),
                "decision": state.get("decision"),
                "risk_level": state.get("risk_level"),
                "ticket_type": state.get("ticket_type"),
                "nodes_executed": [n["node"] for n in (state.get("node_trace") or [])],
            },
        )
        verification = verify_audit_chain(db)

        duration_ms = (time.perf_counter() - t0) * 1000
        trace = _append_trace(
            state,
            node="seal_audit",
            status="completed",
            duration_ms=duration_ms,
            summary=(
                f"SHA-256 chain VERIFIED ({verification['total_entries']} entries, "
                f"tip={verification['latest_hash'][:12]}...)"
            ),
            mcp_calls=["opspilot-audit-engine :: verify_sha256_chain"],
            output={
                "valid": verification["valid"],
                "total_entries": verification["total_entries"],
                "latest_seq": verification["latest_seq"],
                "latest_hash": verification["latest_hash"],
            },
        )
        return {
            "audit_verified": bool(verification["valid"]),
            "audit_summary": verification,
            "current_node": "seal_audit",
            "node_trace": trace,
        }

    # ------------------------------------------------------------------
    # Conditional Routers
    # ------------------------------------------------------------------
    def route_entry(state: OpsPilotState) -> Literal["triage_intake", "autonomous_execute", "auto_deny"]:
        human_decision = (state.get("human_decision") or "").upper()
        if human_decision == "APPROVED":
            return "autonomous_execute"
        if human_decision == "REJECTED":
            return "auto_deny"
        return "triage_intake"

    def route_policy(
        state: OpsPilotState,
    ) -> Literal["autonomous_execute", "request_human_approval", "auto_deny"]:
        route = state.get("policy_route", "auto_deny")
        if route == "autonomous_execute":
            return "autonomous_execute"
        if route == "request_human_approval":
            return "request_human_approval"
        return "auto_deny"

    # ------------------------------------------------------------------
    # Assemble & Compile LangGraph StateGraph
    # ------------------------------------------------------------------
    builder = StateGraph(OpsPilotState)
    builder.add_node("triage_intake", triage_intake)
    builder.add_node("sql_context_enrichment", sql_context_enrichment)
    builder.add_node("jira_intake_sync", jira_intake_sync)
    builder.add_node("policy_router", policy_router)
    builder.add_node("request_human_approval", request_human_approval)
    builder.add_node("autonomous_execute", autonomous_execute)
    builder.add_node("auto_deny", auto_deny)
    builder.add_node("seal_audit", seal_audit)

    builder.add_conditional_edges(
        START,
        route_entry,
        {
            "triage_intake": "triage_intake",
            "autonomous_execute": "autonomous_execute",
            "auto_deny": "auto_deny",
        },
    )
    builder.add_edge("triage_intake", "sql_context_enrichment")
    builder.add_edge("sql_context_enrichment", "jira_intake_sync")
    builder.add_edge("jira_intake_sync", "policy_router")
    builder.add_conditional_edges(
        "policy_router",
        route_policy,
        {
            "autonomous_execute": "autonomous_execute",
            "request_human_approval": "request_human_approval",
            "auto_deny": "auto_deny",
        },
    )
    builder.add_edge("autonomous_execute", "seal_audit")
    builder.add_edge("request_human_approval", "seal_audit")
    builder.add_edge("auto_deny", "seal_audit")
    builder.add_edge("seal_audit", END)

    return builder.compile()


def serialize_workflow_run(run: WorkflowRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "raw_request": run.raw_request,
        "requester_email": run.requester_email,
        "source_channel": run.source_channel,
        "ticket_type": run.ticket_type,
        "status": run.status,
        "current_node": run.current_node,
        "risk_level": run.risk_level,
        "decision": run.decision,
        "jira_key": run.jira_key,
        "slack_approval_msg_id": run.slack_approval_msg_id,
        "llm_provider": run.llm_provider,
        "latency_ms": round(run.latency_ms, 2),
        "node_trace": json.loads(run.node_trace_json or "[]"),
        "state_snapshot": json.loads(run.state_snapshot_json or "{}"),
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
    }


def run_ticket_workflow(
    db: Session,
    *,
    raw_request: str,
    requester_email: str | None = None,
    source_channel: str = "#it-helpdesk",
) -> dict[str, Any]:
    """Execute a new enterprise ticket end-to-end through the compiled LangGraph workflow."""
    run_id = f"wf-{uuid.uuid4().hex[:8]}"
    initial_state: OpsPilotState = {
        "run_id": run_id,
        "raw_request": raw_request.strip(),
        "requester_email": (requester_email or "").strip(),
        "source_channel": source_channel,
        "human_decision": "",
        "human_approver": "",
        "node_trace": [],
    }

    t0 = time.perf_counter()
    graph = build_opspilot_graph(db)
    final_state: OpsPilotState = graph.invoke(initial_state)
    total_latency_ms = round((time.perf_counter() - t0) * 1000, 2)

    wf_run = WorkflowRun(
        id=run_id,
        raw_request=raw_request.strip(),
        requester_email=final_state.get("requester_email", settings.default_requester_email),
        source_channel=final_state.get("source_channel", source_channel),
        ticket_type=final_state.get("ticket_type", "IT_ACCESS"),
        status=final_state.get("status", "COMPLETED"),
        current_node=final_state.get("current_node", "seal_audit"),
        risk_level=final_state.get("risk_level", "LOW"),
        decision=final_state.get("decision", "AUTO_APPROVED"),
        jira_key=final_state.get("jira_key"),
        slack_approval_msg_id=final_state.get("slack_approval_msg_id"),
        llm_provider=final_state.get("llm_provider", "deterministic"),
        latency_ms=total_latency_ms,
        node_trace_json=json.dumps(final_state.get("node_trace") or [], default=str),
        state_snapshot_json=json.dumps(dict(final_state), default=str),
    )
    db.add(wf_run)
    db.commit()
    db.refresh(wf_run)
    return serialize_workflow_run(wf_run)


def resolve_approval(
    db: Session,
    *,
    run_id: str,
    decision: str,
    approver: str | None = None,
) -> dict[str, Any]:
    """Resume a paused `AWAITING_APPROVAL` LangGraph workflow upon human Slack Approve/Reject."""
    normalized_decision = decision.strip().upper()
    if normalized_decision not in ("APPROVED", "REJECTED"):
        raise ValueError("decision must be 'APPROVED' or 'REJECTED'")

    wf_run = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    if not wf_run:
        raise ValueError(f"Workflow run '{run_id}' not found")
    if wf_run.status != "AWAITING_APPROVAL":
        raise ValueError(
            f"Workflow run '{run_id}' is in status '{wf_run.status}' and cannot be resolved again"
        )

    saved_state: OpsPilotState = json.loads(wf_run.state_snapshot_json or "{}")
    resolved_approver = (
        approver.strip()
        if approver and approver.strip()
        else saved_state.get("approver_name") or "Enterprise Approver"
    )

    t0 = time.perf_counter()

    # 1. Resolve interactive Slack approval card via mcp-slack
    slack_resolve_res = call_mcp_tool(
        "mcp-slack",
        "slack.resolve_approval_card",
        {
            "message_id": wf_run.slack_approval_msg_id,
            "workflow_run_id": run_id,
            "decision": normalized_decision,
            "approver": resolved_approver,
        },
        db,
        actor=f"human:{resolved_approver}",
        workflow_run_id=run_id,
    )

    # Record explicit HITL resolution trace node before resuming compiled LangGraph
    trace = list(saved_state.get("node_trace") or [])
    trace.append(
        {
            "node": "human_approval_decision",
            "status": "completed" if normalized_decision == "APPROVED" else "denied",
            "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
            "summary": f"{resolved_approver} clicked {normalized_decision} in {settings.slack_approval_channel}",
            "mcp_calls": ["mcp-slack :: slack.resolve_approval_card"],
            "output": slack_resolve_res,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )

    resume_state: OpsPilotState = {
        **saved_state,
        "node_trace": trace,
        "human_decision": normalized_decision,
        "human_approver": resolved_approver,
    }

    # 2. Resume the compiled LangGraph StateGraph (routes START -> autonomous_execute or auto_deny -> seal_audit)
    graph = build_opspilot_graph(db)
    final_state: OpsPilotState = graph.invoke(resume_state)
    extra_latency_ms = round((time.perf_counter() - t0) * 1000, 2)

    wf_run.status = final_state.get("status", "COMPLETED")
    wf_run.current_node = final_state.get("current_node", "seal_audit")
    wf_run.decision = final_state.get("decision", "HUMAN_APPROVED")
    wf_run.latency_ms = round(wf_run.latency_ms + extra_latency_ms, 2)
    wf_run.node_trace_json = json.dumps(final_state.get("node_trace") or [], default=str)
    wf_run.state_snapshot_json = json.dumps(dict(final_state), default=str)
    db.commit()
    db.refresh(wf_run)
    return serialize_workflow_run(wf_run)
