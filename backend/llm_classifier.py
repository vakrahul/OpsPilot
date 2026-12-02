"""Ticket triage, intent classification, and structured entity extraction.

Uses live OpenAI / Gemini / Groq LLM when API keys are configured and
`SIMULATION_MODE != "simulation"`, with an automatic rock-solid deterministic
structured NLP classifier fallback so OpsPilot works 100% reliably out of the box.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from backend.config import settings

logger = logging.getLogger("opspilot.classifier")

KNOWN_EMPLOYEES = {
    "maya lin": ("maya.lin@acme.io", "Engineering"),
    "maya": ("maya.lin@acme.io", "Engineering"),
    "alex rivera": ("alex.rivera@acme.io", "Engineering"),
    "alex": ("alex.rivera@acme.io", "Engineering"),
    "priya nair": ("priya.nair@acme.io", "Platform"),
    "priya": ("priya.nair@acme.io", "Platform"),
    "david chen": ("david.chen@acme.io", "Finance"),
    "david": ("david.chen@acme.io", "Finance"),
    "sarah jenkins": ("sarah.jenkins@acme.io", "Finance"),
    "marcus vance": ("marcus.vance@acme.io", "IT & Security"),
    "elena rostova": ("elena.rostova@acme.io", "Product"),
    "liam brooks": ("liam.brooks@acme.io", "Marketing"),
    "liam": ("liam.brooks@acme.io", "Marketing"),
}

KNOWN_SYSTEMS_AND_VENDORS = [
    ("GitHub", ["github", "git repo", "repository", "acme-core"]),
    ("AWS", ["aws", "amazon web services", "iam", "ec2", "s3", "eks"]),
    ("Datadog", ["datadog", "apm"]),
    ("OpenAI", ["openai", "chatgpt", "gpt api"]),
    ("Anthropic", ["anthropic", "claude api"]),
    ("Snowflake", ["snowflake", "warehouse"]),
    ("Okta", ["okta", "sso", "mfa"]),
    ("Kubernetes", ["kubernetes", "k8s", "cluster"]),
    ("Figma", ["figma"]),
    ("Jira", ["jira", "confluence", "atlassian"]),
    ("Slack", ["slack"]),
    ("Linear", ["linear"]),
    ("Notion", ["notion"]),
    ("Salesforce", ["salesforce", "crm"]),
    ("Stripe", ["stripe"]),
    ("Vercel", ["vercel"]),
    ("Cloudflare", ["cloudflare"]),
    ("VPN", ["vpn", "wireguard", "tailscale"]),
    ("Production Database", ["prod db", "production database", "postgres prod"]),
]

KNOWN_DEPARTMENTS = [
    ("IT & Security", ["it & security", "security", "infosec", "it ops"]),
    ("Engineering", ["engineering", "eng ", "backend", "frontend", "observability"]),
    ("Platform", ["platform", "sre", "infrastructure", "infra", "devops"]),
    ("Finance", ["finance", "fp&a", "accounting", "procurement"]),
    ("Product", ["product", "design"]),
    ("Marketing", ["marketing", "growth", "campaigns"]),
]

ELEVATED_KEYWORDS = [
    "admin",
    "administrator",
    "root",
    "superuser",
    "owner",
    "prod ",
    "production",
    "iam admin",
    "iam role",
    "dba",
    "delete",
    "write-prod",
    "full access",
    "cluster-admin",
    "break-glass",
]

POLICY_VIOLATION_PATTERNS = [
    r"\bbypass\s+(approval|policy|security|mfa)\b",
    r"\bdisable\s+(mfa|2fa|audit|logging|sso)\b",
    r"\bshare\s+(password|credentials|root\s+key|api\s+key)\b",
    r"\bexport\s+(customer\s+pii|ssn|credit\s+cards?)\b",
    r"\bpersonal\s+(gmail|account|laptop)\b.*\b(customer|production|pii)\b",
]

FINANCE_KEYWORDS = [
    "$",
    "usd",
    "budget",
    "invoice",
    "purchase",
    "po ",
    "upgrade",
    "credits",
    "subscription",
    "license",
    "renewal",
    "expense",
    "reimburse",
    "saas",
    "spend",
    "seat",
    "annual",
    "vendor",
    "cost",
]

INCIDENT_KEYWORDS = [
    "outage",
    "down",
    "broken",
    "incident",
    "error 500",
    "crash",
    "locked out",
    "cannot login",
    "can't login",
    "latency spike",
    "p0",
    "sev1",
]

ACCESS_KEYWORDS = [
    "access",
    "grant",
    "role",
    "permission",
    "read",
    "write",
    "admin",
    "repo",
    "iam",
    "okta",
    "sso",
    "vpn",
    "provision",
    "onboarding",
    "member",
    "viewer",
]


def _extract_amount_usd(text: str) -> float | None:
    # Matches "$4,800", "$650.50", "$12k", "4800 USD", "USD 1,200"
    m_k = re.search(r"\$\s*(\d+(?:\.\d+)?)\s*[kK]\b", text)
    if m_k:
        return round(float(m_k.group(1)) * 1000.0, 2)

    m_dollar = re.search(r"\$\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?", text)
    if m_dollar:
        whole = m_dollar.group(1).replace(",", "")
        frac = m_dollar.group(2) or "00"
        return round(float(f"{whole}.{frac}"), 2)

    m_usd = re.search(r"\b(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\s*(?:usd|dollars)\b", text, re.IGNORECASE)
    if m_usd:
        whole = m_usd.group(1).replace(",", "")
        frac = m_usd.group(2) or "00"
        return round(float(f"{whole}.{frac}"), 2)

    return None


def _extract_system_or_vendor(text: str) -> str:
    lower = text.lower()
    for canonical, triggers in KNOWN_SYSTEMS_AND_VENDORS:
        if any(t in lower for t in triggers):
            return canonical
    # Fallback: try to capture capitalized brand/tool token after "for" or "to"
    m = re.search(r"\b(?:for|to|access to|in)\s+([A-Z][A-Za-z0-9\-_]{2,24})", text)
    if m:
        return m.group(1)
    return "Enterprise Resource"


def _extract_access_role(text: str) -> str:
    lower = text.lower()
    if "prod" in lower and ("admin" in lower or "iam" in lower):
        return "Production Admin IAM"
    if "admin" in lower or "administrator" in lower:
        return "Administrator"
    if "root" in lower or "superuser" in lower:
        return "Root Superuser"
    if "owner" in lower:
        return "Organization Owner"
    if "dba" in lower:
        return "Database Administrator"
    if "read" in lower or "viewer" in lower:
        return "Read Access"
    if "write" in lower or "developer" in lower or "contributor" in lower:
        return "Developer Write"
    if "vpn" in lower:
        return "Corporate VPN Access"
    return "Standard Member"


def _extract_environment(text: str) -> str:
    lower = text.lower()
    if "prod" in lower or "production" in lower:
        return "prod"
    if "staging" in lower or "stage" in lower:
        return "staging"
    if "dev" in lower or "sandbox" in lower:
        return "dev"
    return "corp"


def _extract_requester(text: str, provided_email: str | None) -> tuple[str, str | None]:
    # 1. Explicit email inside text
    m_email = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)
    if m_email:
        return m_email.group(0).lower(), None

    # 2. Known employee name mentioned in request text (prefer mentioning target recipient)
    lower = text.lower()
    for name_key, (email, dept) in KNOWN_EMPLOYEES.items():
        if re.search(rf"\b{re.escape(name_key)}\b", lower):
            return email, dept

    # 3. Caller-supplied requester email
    if provided_email and provided_email.strip():
        return provided_email.strip().lower(), None

    return settings.default_requester_email, None


def _extract_department(text: str, inferred_dept: str | None) -> str | None:
    lower = text.lower()
    for dept, keywords in KNOWN_DEPARTMENTS:
        if any(k in lower for k in keywords):
            return dept
    return inferred_dept


def deterministic_classify(
    request_text: str,
    requester_email: str | None = None,
    source_channel: str = "#it-helpdesk",
) -> dict[str, Any]:
    """Fast, deterministic structured NLP classifier & entity extractor."""
    text = request_text.strip()
    lower = text.lower()

    extracted_email, name_dept = _extract_requester(text, requester_email)
    amount_usd = _extract_amount_usd(text)
    resource = _extract_system_or_vendor(text)
    department = _extract_department(text, name_dept)
    access_role = _extract_access_role(text)
    environment = _extract_environment(text)

    # Check policy violation first
    violation_reason = ""
    for pat in POLICY_VIOLATION_PATTERNS:
        if re.search(pat, lower):
            violation_reason = (
                "Request violates Acme Zero-Trust Security Policy (prohibited attempt to bypass "
                "security controls, disable MFA/audit, or exfiltrate restricted credentials/PII)."
            )
            break

    is_elevated = any(kw in lower for kw in ELEVATED_KEYWORDS) or environment == "prod"

    if violation_reason:
        ticket_type = "POLICY_VIOLATION"
        urgency = "Critical"
        summary = f"[Policy Alert] Blocked Compliance Request — {resource}"
        reasoning = violation_reason
    elif amount_usd is not None or (
        source_channel == "#finance-ops" and any(k in lower for k in FINANCE_KEYWORDS)
    ):
        ticket_type = "FINANCE_SPEND"
        if amount_usd is None:
            amount_usd = 500.0
        urgency = "High" if amount_usd > settings.finance_auto_approve_limit_usd else "Medium"
        summary = f"Finance Spend: ${amount_usd:,.0f} {resource} ({department or 'Dept TBD'})"
        reasoning = (
            f"Classified as FINANCE_SPEND for vendor '{resource}' (${amount_usd:,.2f}). "
            f"Threshold policy: <= ${settings.finance_auto_approve_limit_usd:,.0f} auto-approves within budget; "
            f"> ${settings.finance_auto_approve_limit_usd:,.0f} requires Finance VP Slack approval."
        )
    elif any(k in lower for k in INCIDENT_KEYWORDS) and not any(k in lower for k in ("grant", "access", "role")):
        ticket_type = "IT_INCIDENT"
        urgency = "Critical" if any(k in lower for k in ("outage", "p0", "sev1", "down")) else "High"
        summary = f"IT Incident: {resource} — {text[:70]}"
        reasoning = f"Classified as IT_INCIDENT impacting '{resource}' with urgency={urgency}."
    elif any(k in lower for k in ACCESS_KEYWORDS) or source_channel == "#it-helpdesk":
        ticket_type = "IT_ACCESS"
        urgency = "High" if is_elevated else "Low"
        summary = f"IT Access: Grant {resource} {access_role} ({environment.upper()})"
        reasoning = (
            f"Classified as IT_ACCESS targeting '{resource}' role '{access_role}' in '{environment}'. "
            + (
                "Elevated / production privilege detected -> requires Security Director HITL approval."
                if is_elevated
                else "Standard L1 least-privilege grant -> eligible for autonomous execution."
            )
        )
    else:
        ticket_type = "IT_ACCESS"
        urgency = "Low"
        summary = f"Enterprise Ops Request: {resource}"
        reasoning = "Defaulted to standard L1 IT operational triage."

    return {
        "ticket_type": ticket_type,
        "requester_email": extracted_email,
        "resource_target": resource,
        "vendor": resource if ticket_type == "FINANCE_SPEND" else "",
        "access_role": access_role if ticket_type == "IT_ACCESS" else "",
        "environment": environment,
        "amount_usd": amount_usd,
        "department": department or "",
        "urgency": urgency,
        "is_elevated_access": bool(is_elevated and ticket_type == "IT_ACCESS"),
        "policy_violation_reason": violation_reason,
        "summary": summary[:200],
        "reasoning": reasoning,
        "provider": "deterministic",
    }


def _call_live_llm(request_text: str, requester_email: str | None, source_channel: str) -> dict[str, Any] | None:
    """Invoke live OpenAI / Gemini / Groq API for structured JSON classification."""
    provider = settings.active_llm_provider
    if provider == "deterministic":
        return None

    system_prompt = (
        "You are OpsPilot, an enterprise IT and Finance triage agent. "
        "Classify the incoming request and return ONLY valid JSON with these exact keys:\n"
        "- ticket_type: one of IT_ACCESS, FINANCE_SPEND, IT_INCIDENT, POLICY_VIOLATION\n"
        "- requester_email: email string (use provided default if none found in text)\n"
        "- resource_target: short system/repo/vendor name (e.g. GitHub, AWS, Datadog, OpenAI)\n"
        "- vendor: vendor name if FINANCE_SPEND else empty string\n"
        "- access_role: role name if IT_ACCESS (e.g. Read Access, Production Admin IAM) else empty string\n"
        "- environment: one of corp, dev, staging, prod\n"
        "- amount_usd: float or null\n"
        "- department: department name if explicitly mentioned else empty string\n"
        "- urgency: one of Low, Medium, High, Critical\n"
        "- is_elevated_access: boolean (true if admin, root, owner, IAM admin, DBA, or prod write/admin)\n"
        "- policy_violation_reason: non-empty string only if request tries to bypass controls/MFA or exfiltrate PII\n"
        "- summary: crisp Jira ticket summary under 90 characters\n"
        "- reasoning: 1-2 sentence triage explanation"
    )
    user_prompt = (
        f"Source channel: {source_channel}\n"
        f"Default requester email: {requester_email or settings.default_requester_email}\n"
        f"Request text: {request_text}"
    )

    try:
        if provider == "openai":
            resp = httpx.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                json={
                    "model": settings.openai_model,
                    "response_format": {"type": "json_object"},
                    "temperature": 0.0,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
                timeout=12.0,
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            parsed["provider"] = f"openai:{settings.openai_model}"
            return parsed

        if provider == "groq":
            resp = httpx.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {settings.groq_api_key}"},
                json={
                    "model": settings.groq_model,
                    "response_format": {"type": "json_object"},
                    "temperature": 0.0,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
                timeout=12.0,
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            parsed["provider"] = f"groq:{settings.groq_model}"
            return parsed

        if provider == "gemini":
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{settings.gemini_model}:generateContent?key={settings.gemini_api_key}"
            )
            resp = httpx.post(
                url,
                json={
                    "contents": [
                        {"parts": [{"text": f"{system_prompt}\n\n{user_prompt}"}]}
                    ],
                    "generationConfig": {
                        "temperature": 0.0,
                        "responseMimeType": "application/json",
                    },
                },
                timeout=12.0,
            )
            resp.raise_for_status()
            text_out = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text_out)
            parsed["provider"] = f"gemini:{settings.gemini_model}"
            return parsed
    except Exception as exc:
        logger.warning("Live LLM (%s) failed (%s); falling back to deterministic classifier.", provider, exc)

    return None


def classify_ticket(
    request_text: str,
    requester_email: str | None = None,
    source_channel: str = "#it-helpdesk",
) -> dict[str, Any]:
    """Run live LLM classification when configured, always backed by deterministic parser."""
    baseline = deterministic_classify(request_text, requester_email, source_channel)
    llm_result = _call_live_llm(request_text, requester_email, source_channel)
    if not llm_result or not isinstance(llm_result, dict):
        return baseline

    # Merge safely with deterministic baseline to guarantee schema completeness
    valid_types = {"IT_ACCESS", "FINANCE_SPEND", "IT_INCIDENT", "POLICY_VIOLATION"}
    merged = dict(baseline)
    if llm_result.get("ticket_type") in valid_types:
        merged["ticket_type"] = llm_result["ticket_type"]
    for key in (
        "resource_target",
        "vendor",
        "access_role",
        "environment",
        "department",
        "urgency",
        "policy_violation_reason",
        "summary",
        "reasoning",
    ):
        val = llm_result.get(key)
        if isinstance(val, str) and val.strip():
            merged[key] = val.strip()
    llm_email = llm_result.get("requester_email")
    if isinstance(llm_email, str) and "@" in llm_email and "." in llm_email:
        merged["requester_email"] = llm_email.strip().lower()
    if llm_result.get("amount_usd") is not None:
        try:
            merged["amount_usd"] = round(float(llm_result["amount_usd"]), 2)
        except (TypeError, ValueError):
            pass
    if isinstance(llm_result.get("is_elevated_access"), bool):
        merged["is_elevated_access"] = llm_result["is_elevated_access"] or baseline["is_elevated_access"]
    merged["provider"] = llm_result.get("provider", settings.active_llm_provider)
    return merged
