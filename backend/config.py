"""Configuration loader for OpsPilot.

Loads environment variables in priority order:
  1. Process environment variables
  2. Local project `.env` (`ops-pilot/.env`)
  3. Parent shared suite `.env` (`fde-projects/.env`)
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PARENT_SUITE_ROOT = PROJECT_ROOT.parent

LOCAL_ENV_PATH = PROJECT_ROOT / ".env"
PARENT_ENV_PATH = PARENT_SUITE_ROOT / ".env"

# Load local first, then parent shared `.env` (override=False preserves higher-precedence values)
if LOCAL_ENV_PATH.exists():
    load_dotenv(LOCAL_ENV_PATH, override=False)
if PARENT_ENV_PATH.exists():
    load_dotenv(PARENT_ENV_PATH, override=False)


def _normalize_database_url(raw_url: str | None) -> str:
    if not raw_url or not raw_url.strip():
        default_sqlite = (PROJECT_ROOT / "ops_pilot.db").resolve().as_posix()
        return f"sqlite:///{default_sqlite}"
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg2://", 1)
    if url.startswith("postgresql://") and "+psycopg" not in url:
        return url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


@dataclass(frozen=True)
class Settings:
    app_name: str
    app_version: str
    simulation_mode: str
    database_url: str
    database_backend: str

    # LLM configuration
    openai_api_key: str
    gemini_api_key: str
    groq_api_key: str
    openai_model: str
    gemini_model: str
    groq_model: str
    active_llm_provider: str
    active_llm_model: str

    # Optional external Slack / Jira dispatch
    slack_bot_token: str
    slack_signing_secret: str
    slack_approval_channel: str
    slack_live_enabled: bool

    jira_base_url: str
    jira_email: str
    jira_api_token: str
    jira_project_key: str
    jira_live_enabled: bool

    # Governance & approval policy thresholds
    finance_auto_approve_limit_usd: float
    default_requester_email: str
    it_security_approver_name: str
    it_security_approver_email: str
    finance_vp_approver_name: str
    finance_vp_approver_email: str


def load_settings() -> Settings:
    simulation_mode = os.getenv("SIMULATION_MODE", "auto").strip().lower() or "auto"
    db_url = _normalize_database_url(os.getenv("DATABASE_URL"))
    db_backend = "postgresql" if db_url.startswith("postgresql") else "sqlite"

    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()

    openai_model = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-2.0-flash").strip() or "gemini-2.0-flash"
    groq_model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip() or "llama-3.3-70b-versatile"

    active_provider = "deterministic"
    active_model = "opspilot-rule-nlp-v1"
    if simulation_mode != "simulation":
        if openai_key:
            active_provider = "openai"
            active_model = openai_model
        elif gemini_key:
            active_provider = "gemini"
            active_model = gemini_model
        elif groq_key:
            active_provider = "groq"
            active_model = groq_model

    slack_bot_token = os.getenv("SLACK_BOT_TOKEN", "").strip()
    slack_signing_secret = os.getenv("SLACK_SIGNING_SECRET", "").strip()
    slack_approval_channel = os.getenv("SLACK_APPROVAL_CHANNEL", "#ops-approvals").strip() or "#ops-approvals"
    slack_live = bool(slack_bot_token) and simulation_mode != "simulation"

    jira_base_url = os.getenv("JIRA_BASE_URL", "").strip().rstrip("/")
    jira_email = os.getenv("JIRA_EMAIL", "").strip()
    jira_api_token = os.getenv("JIRA_API_TOKEN", "").strip()
    jira_project_key = os.getenv("JIRA_PROJECT_KEY", "OPS").strip().upper() or "OPS"
    jira_live = bool(jira_base_url and jira_email and jira_api_token) and simulation_mode != "simulation"

    try:
        finance_limit = float(os.getenv("FINANCE_AUTO_APPROVE_LIMIT_USD", "1500.0"))
    except ValueError:
        finance_limit = 1500.0

    return Settings(
        app_name="OpsPilot",
        app_version="1.0.0",
        simulation_mode=simulation_mode,
        database_url=db_url,
        database_backend=db_backend,
        openai_api_key=openai_key,
        gemini_api_key=gemini_key,
        groq_api_key=groq_key,
        openai_model=openai_model,
        gemini_model=gemini_model,
        groq_model=groq_model,
        active_llm_provider=active_provider,
        active_llm_model=active_model,
        slack_bot_token=slack_bot_token,
        slack_signing_secret=slack_signing_secret,
        slack_approval_channel=slack_approval_channel,
        slack_live_enabled=slack_live,
        jira_base_url=jira_base_url,
        jira_email=jira_email,
        jira_api_token=jira_api_token,
        jira_project_key=jira_project_key,
        jira_live_enabled=jira_live,
        finance_auto_approve_limit_usd=finance_limit,
        default_requester_email="maya.lin@acme.io",
        it_security_approver_name="Marcus Vance",
        it_security_approver_email="marcus.vance@acme.io",
        finance_vp_approver_name="Sarah Jenkins",
        finance_vp_approver_email="sarah.jenkins@acme.io",
    )


settings = load_settings()
