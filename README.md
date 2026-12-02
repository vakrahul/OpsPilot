# OpsPilot — Autonomous Enterprise Ticket & Workflow Agent

**OpsPilot** is an agentic enterprise IT & Finance automation platform powered by a compiled **LangGraph `StateGraph`** workflow engine, **3 real Model Context Protocol (MCP) JSON-RPC 2.0 servers** (`mcp-slack`, `mcp-jira`, `mcp-sql`), PostgreSQL/SQLite persistence, and a **tamper-evident SHA-256 hash-chained audit ledger**.

![OpsPilot Mission Control](demo/02-opspilot-thumb.png)

> **Narrated Demo Walkthrough:** Watch [`demo/OpsPilot-Demo.mp4`](demo/OpsPilot-Demo.mp4) (`2m 32s`, 1440×900 with voiceover) · Subtitles: [`demo/OpsPilot-Demo.srt`](demo/OpsPilot-Demo.srt) · Transcript: [`demo/OpsPilot-Demo-script.txt`](demo/OpsPilot-Demo-script.txt)

---

## Architecture Overview

```
Incoming Enterprise Request (Slack / Mission Control Composer)
        │
        ▼
┌──────────────────────────────────────────────────────────┐
│           Compiled LangGraph StateGraph Engine           │
│  triage_intake ──► sql_context_enrichment                │
│                         │                                │
│                         ▼                                │
│                 jira_intake_sync                         │
│                         │                                │
│                         ▼                                │
│                   policy_router  (Conditional Edge)      │
│         ┌───────────────┼───────────────┐                │
│         ▼               ▼               ▼                │
│ autonomous_execute  request_human   auto_deny            │
│ (L1 IT / <=$1.5K)   _approval       (Over-Budget /       │
│                     (HITL Slack)     Policy Violation)   │
│         │               │               │                │
│         └───────────────┴───────────────┘                │
│                         ▼                                │
│                    seal_audit (SHA-256 Chain Verify)     │
└──────────────────────────────────────────────────────────┘
        │                 │                 │
        ▼                 ▼                 ▼
  POST /mcp/slack    POST /mcp/jira    POST /mcp/sql
 (JSON-RPC 2.0)     (JSON-RPC 2.0)    (JSON-RPC 2.0 +
                                       Read-Only SQL Guard)
```

### Three Real MCP JSON-RPC 2.0 Servers
Every server implements `initialize`, `tools/list`, and `tools/call` and automatically writes a SHA-256 hash-chained record into `audit_logs`:
- **`mcp-slack` (`/mcp/slack`)**: `slack.post_message`, `slack.post_approval_card`, `slack.resolve_approval_card`, `slack.list_messages`
- **`mcp-jira` (`/mcp/jira`)**: `jira.create_ticket`, `jira.transition_ticket`, `jira.add_comment`, `jira.list_tickets`
- **`mcp-sql` (`/mcp/sql`)**: `sql.lookup_employee`, `sql.check_dept_budget`, `sql.grant_access`, `sql.commit_expense`, `sql.query_readonly` (strictly blocks DDL/DML/comment/multi-statement SQL injection)

### Governance & HITL Approval Policy
- **L1 IT Access** (e.g., GitHub Read Access): Zero-touch autonomous provisioning (`sql.grant_access` + Jira `RESOLVED` + Slack confirmation).
- **Elevated IT Access** (e.g., Prod AWS Admin IAM): Pauses workflow in `AWAITING_APPROVAL`, posts interactive Approve/Reject card to `#ops-approvals`, transitions Jira to `IN_REVIEW`.
- **Finance <= $1,500 (within dept budget)**: Auto-debits live SQL `department_budgets`, issues PO (`PO-2026-xxxx`), resolves Jira ticket.
- **Finance > $1,500**: Pauses for VP Finance sign-off in Slack `#ops-approvals`; clicking **Approve** resumes the compiled LangGraph graph to debit SQL budget and resolve Jira.
- **Over-Budget / Policy Violations**: Automatically denied with audit trail.

---

## Quick Start (Local Python 3.12)

```powershell
cd c:\Users\RAHUL\meo\fde-projects\ops-pilot
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\uvicorn backend.main:app --host 127.0.0.1 --port 8002 --reload
```

Open **http://127.0.0.1:8002** for the OpsPilot Enterprise Mission Control UI.

### Run Pytest Suite
```powershell
.\.venv\Scripts\pytest -v
```

### Run with Docker Compose (PostgreSQL 16 + OpsPilot)
```powershell
docker compose up --build
```

---

## Environment Configuration
OpsPilot automatically loads `.env` from both the local project directory (`./.env`) and the shared parent suite (`../.env`):
- Provide `OPENAI_API_KEY`, `GEMINI_API_KEY`, or `GROQ_API_KEY` to enable live LLM triage & entity extraction (otherwise runs seamlessly on the deterministic NLP engine).
- Provide `DATABASE_URL` for PostgreSQL (automatically falls back to local SQLite if unset/unreachable).
- Optionally provide `SLACK_BOT_TOKEN` or `JIRA_BASE_URL` + `JIRA_EMAIL` + `JIRA_API_TOKEN` for live outbound sync alongside the built-in interactive enterprise simulator.
