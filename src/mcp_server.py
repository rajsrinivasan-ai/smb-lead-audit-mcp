"""FastMCP Streamable HTTP server and Starlette ASGI app for smb-lead-audit-mcp.

Exposes:
- MCP Streamable HTTP endpoint at ``/mcp`` (stateless HTTP mode for Apify Standby & Railway)
- Health & metadata probes at ``GET /health`` and ``GET /``
- Optional JSON REST endpoints at ``/api/v1/*`` guarded by ``SMB_AUDIT_API_KEY`` when set

Strict billing invariant:
``charge_event`` is ONLY called after ``SmbAuditService`` succeeds and returns
verified non-empty output. ``UnsafeUrlError``, ``WebsiteFetchError``, ``ValueError``,
empty outputs, and failed URLs in batch runs are NEVER billed.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from src.billing import EVENT_PRICES_USD, charge_event
from src.fetcher import WebsiteFetchError
from src.models import AgencyPitchBrief, ContactExtractionResult, SmbWebsiteAudit
from src.service import SmbAuditService
from src.url_guard import UnsafeUrlError

logger = logging.getLogger(__name__)

SERVICE_NAME = "smb-lead-audit-mcp"
SERVICE_VERSION = "0.1.0"
MAX_MCP_BATCH_URLS = 50

MCP_INSTRUCTIONS = (
    "Deterministic Local SMB Website, Online Booking, Chat Widget & AI-Readiness Lead "
    "Audit MCP server built for AI voice, receptionist, and automation agencies. "
    "Every contact, tech stack signal, conversion gap, and 0-100 opportunity score is "
    "extracted deterministically from live inspected HTML/HTTP responses with explicit evidence. "
    "Use audit_smb_website for a full single-prospect audit, batch_audit_leads to qualify "
    "up to 50 prospect websites in one call, extract_business_contacts for lightweight "
    "public email/phone/social discovery, and generate_agency_pitch_brief for structured "
    "cold email subjects, Loom talking points, and outreach hooks grounded strictly in "
    "verified website gaps."
)

TOOL_NAMES = [
    "audit_smb_website",
    "batch_audit_leads",
    "extract_business_contacts",
    "generate_agency_pitch_brief",
]

REST_ENDPOINTS = [
    "/api/v1/audit",
    "/api/v1/batch-audit",
    "/api/v1/contacts",
    "/api/v1/pitch-brief",
]


# ---------------------------------------------------------------------------
# Input & Output Validation Helpers (shared with src/main.py)
# ---------------------------------------------------------------------------


def validate_url(url: Any) -> str:
    """Validate and trim a single non-empty URL string."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url must be a non-empty string")
    return url.strip()


def validate_urls_list(
    urls: Any,
    *,
    max_count: int | None = None,
) -> list[str]:
    """Validate a non-empty list of URL strings (optionally bounded by max_count)."""
    if not isinstance(urls, list) or len(urls) == 0:
        raise ValueError("urls must be a non-empty list of website URL strings")
    cleaned = [validate_url(item) for item in urls]
    if max_count is not None and len(cleaned) > max_count:
        raise ValueError(
            f"urls must contain between 1 and {max_count} URLs, got {len(cleaned)}"
        )
    return cleaned


def validate_optional_str(value: Any, field_name: str) -> str | None:
    """Normalize an optional text field, returning None when blank."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    stripped = value.strip()
    return stripped or None


def is_valid_audit(audit: SmbWebsiteAudit | None) -> bool:
    """Return True if an SmbWebsiteAudit contains verified non-empty inspection data."""
    if audit is None:
        return False
    return bool(
        audit.domain
        and audit.domain.strip()
        and audit.normalized_url
        and audit.normalized_url.strip()
        and audit.pages_inspected
    )


def is_valid_contact_extraction(result: ContactExtractionResult | None) -> bool:
    """Return True if ContactExtractionResult contains verified non-empty page inspection."""
    if result is None:
        return False
    return bool(
        result.domain
        and result.domain.strip()
        and result.normalized_url
        and result.normalized_url.strip()
        and result.pages_inspected
    )


def is_valid_pitch_brief(brief: AgencyPitchBrief | None) -> bool:
    """Return True if AgencyPitchBrief contains complete grounded outreach content."""
    if brief is None:
        return False
    return bool(
        brief.domain
        and brief.domain.strip()
        and brief.business_name
        and brief.business_name.strip()
        and brief.recommended_package
        and brief.recommended_package.strip()
    )


def normalize_batch_result(result: Any) -> tuple[dict[str, Any], int]:
    """Normalize batch_audit_leads output and return (normalized_dict, billable_count).

    Handles both ``audited_count``/``requested_count``/``hot_count`` and
    ``SmbAuditService``'s ``succeeded_count``/``total_submitted``/``tier_counts`` keys
    while guaranteeing 0 billable units when no valid audits succeeded.
    """
    if not isinstance(result, dict):
        raise ValueError("Invalid batch audit response format")
    audits = result.get("audits")
    if not isinstance(audits, list):
        raise ValueError("Batch audit result missing 'audits' list")
    failed = result.get("failed")
    if failed is None:
        failed = []
    if not isinstance(failed, list):
        raise ValueError("Batch audit result has invalid 'failed' list")

    if "audited_count" in result:
        raw_count = result["audited_count"]
    elif "succeeded_count" in result:
        raw_count = result["succeeded_count"]
    else:
        raw_count = len(audits)

    if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
        raise ValueError(f"Invalid audited_count in batch result: {raw_count!r}")

    billable_count = 0 if (raw_count == 0 or len(audits) == 0) else min(raw_count, len(audits))

    tier_counts = result.get("tier_counts") if isinstance(result.get("tier_counts"), dict) else {}
    normalized = dict(result)
    normalized.setdefault(
        "requested_count",
        result.get("total_submitted", len(audits) + len(failed)),
    )
    normalized["audited_count"] = billable_count
    normalized.setdefault("failed_count", len(failed))
    normalized.setdefault("hot_count", int(tier_counts.get("hot", 0)))
    normalized.setdefault("warm_count", int(tier_counts.get("warm", 0)))
    normalized.setdefault("low_count", int(tier_counts.get("low", 0)))
    normalized["audits"] = audits
    normalized["failed"] = failed
    return normalized, billable_count


def extract_billable_batch_count(result: Any) -> int:
    """Return exact billable audited count from batch_audit_leads result (0 if none succeeded)."""
    _, billable_count = normalize_batch_result(result)
    return billable_count


def _extract_mcp_request_id() -> str | None:
    """Read Apify Standby request ID from current MCP HTTP headers, if available."""
    try:
        headers = get_http_headers(include={"x-actor-request-id", "x-apify-request-id"})
    except Exception:
        return None
    if not headers:
        return None
    return headers.get("x-actor-request-id") or headers.get("x-apify-request-id")


def _extract_http_request_id(request: Request) -> str | None:
    """Read Apify Standby request ID from an incoming Starlette Request."""
    return request.headers.get("x-actor-request-id") or request.headers.get(
        "x-apify-request-id"
    )


# ---------------------------------------------------------------------------
# FastMCP Server Factory
# ---------------------------------------------------------------------------


def create_mcp_server(service: SmbAuditService | None = None) -> FastMCP:
    """Create and configure the FastMCP server exposing all 4 SMB Lead Audit tools."""
    svc = service if service is not None else SmbAuditService()

    mcp = FastMCP(
        name=SERVICE_NAME,
        instructions=MCP_INSTRUCTIONS,
        version=SERVICE_VERSION,
    )

    @mcp.tool(
        name="audit_smb_website",
        description=(
            "Run a complete deterministic website gap audit for a single local SMB "
            "(HVAC, dental, plumbing, roofing, medspa, legal, home services, etc.). "
            "Detects public contacts (emails, phones, clickable tel: links, contact forms, "
            "socials), online booking providers, live/AI chat widgets, SMS/quote/24-7 CTAs, "
            "HTTPS/mobile/CMS/tracking pixels/LocalBusiness schema, concrete GapEvidence, "
            "0-100 AI Voice Fit & Automation Gap scores, and factual outreach hooks."
        ),
    )
    async def audit_smb_website(
        url: str,
        business_name: str | None = None,
        industry: str | None = None,
        inspect_contact_page: bool = True,
    ) -> dict[str, Any]:
        clean_url = validate_url(url)
        clean_name = validate_optional_str(business_name, "business_name")
        clean_industry = validate_optional_str(industry, "industry")
        audit = await svc.audit_website(
            url=clean_url,
            business_name=clean_name,
            industry=clean_industry,
            inspect_contact_page=bool(inspect_contact_page),
        )
        if not is_valid_audit(audit):
            raise ValueError(f"Empty or incomplete website audit returned for {clean_url}")

        await charge_event(
            "smb-audit",
            count=1,
            request_id=_extract_mcp_request_id(),
        )
        return audit.model_dump(mode="json")

    @mcp.tool(
        name="batch_audit_leads",
        description=(
            "Concurrently audit and qualify a batch of 1 to 50 local SMB prospect websites "
            "in one call. Returns requested/audited/failed counts, hot/warm/low tier counts, "
            "full deterministic audit objects sorted by opportunity, and per-URL failure details. "
            "Fair billing: charges strictly per successfully audited website (0 charges for "
            "unreachable, invalid, or SSRF-blocked URLs)."
        ),
    )
    async def batch_audit_leads(
        urls: list[str],
        industry: str | None = None,
        inspect_contact_page: bool = True,
    ) -> dict[str, Any]:
        clean_urls = validate_urls_list(urls, max_count=MAX_MCP_BATCH_URLS)
        clean_industry = validate_optional_str(industry, "industry")
        result = await svc.batch_audit_leads(
            urls=clean_urls,
            industry=clean_industry,
            inspect_contact_page=bool(inspect_contact_page),
        )
        normalized_result, billable_count = normalize_batch_result(result)
        if billable_count > 0:
            await charge_event(
                "smb-audit",
                count=billable_count,
                request_id=_extract_mcp_request_id(),
            )
        return normalized_result

    @mcp.tool(
        name="extract_business_contacts",
        description=(
            "Lightweight deterministic extraction of publicly listed business contact info "
            "from an SMB homepage and optional contact page: emails, phone numbers, clickable "
            "tel: link detection, contact form presence, contact page URL, and public social "
            "profiles (Facebook, Instagram, LinkedIn, YouTube, TikTok, X, Yelp)."
        ),
    )
    async def extract_business_contacts(
        url: str,
        inspect_contact_page: bool = True,
    ) -> dict[str, Any]:
        clean_url = validate_url(url)
        result = await svc.extract_contacts(
            url=clean_url,
            inspect_contact_page=bool(inspect_contact_page),
        )
        if not is_valid_contact_extraction(result):
            raise ValueError(f"Empty contact extraction result returned for {clean_url}")

        await charge_event(
            "contact-extract",
            count=1,
            request_id=_extract_mcp_request_id(),
        )
        return result.model_dump(mode="json")

    @mcp.tool(
        name="generate_agency_pitch_brief",
        description=(
            "Generate a structured, deterministic B2B agency discovery & outreach brief "
            "grounded strictly in verified website audit gaps. Includes priority tier, "
            "AI Voice Fit & Automation Gap scores, recommended service package, top verified "
            "gaps with evidence, cold email subject options, Loom audit video talking points, "
            "factual outreach opening lines, and extracted business contacts."
        ),
    )
    async def generate_agency_pitch_brief(
        url: str,
        business_name: str | None = None,
        industry: str | None = None,
    ) -> dict[str, Any]:
        clean_url = validate_url(url)
        clean_name = validate_optional_str(business_name, "business_name")
        clean_industry = validate_optional_str(industry, "industry")
        brief = await svc.generate_pitch_brief(
            url=clean_url,
            business_name=clean_name,
            industry=clean_industry,
        )
        if not is_valid_pitch_brief(brief):
            raise ValueError(f"Empty or incomplete pitch brief returned for {clean_url}")

        await charge_event(
            "pitch-brief",
            count=1,
            request_id=_extract_mcp_request_id(),
        )
        return brief.model_dump(mode="json")

    return mcp


# ---------------------------------------------------------------------------
# Starlette ASGI App Factory (Standby + Railway + Optional REST API)
# ---------------------------------------------------------------------------


def _check_rest_api_key(request: Request) -> JSONResponse | None:
    """Verify Bearer token against SMB_AUDIT_API_KEY if configured."""
    expected_key = os.environ.get("SMB_AUDIT_API_KEY", "").strip()
    if not expected_key:
        return None

    auth_header = request.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token or not hmac.compare_digest(token, expected_key):
        return JSONResponse(
            {"error": "unauthorized", "detail": "Invalid or missing Bearer token"},
            status_code=401,
        )
    return None


async def _read_json_or_query(request: Request) -> dict[str, Any]:
    """Parse JSON body for POST requests or query params for GET requests."""
    if request.method == "GET":
        return dict(request.query_params)
    raw_body = await request.body()
    if not raw_body:
        return {}
    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON request body: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("JSON request body must be an object")
    return payload


def _parse_optional_bool(value: Any, default: bool, field_name: str) -> bool:
    """Parse boolean flag from JSON or query string parameters."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    raise ValueError(f"{field_name} must be a boolean")


def _parse_optional_int(value: Any, default: int, field_name: str) -> int:
    """Parse integer parameter from JSON or query string."""
    if value is None or value == "":
        return default
    if isinstance(value, (bool, float)):
        raise ValueError(f"{field_name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer") from exc


def _error_response(exc: Exception) -> JSONResponse:
    """Map domain exceptions to clean HTTP responses (never billed)."""
    if isinstance(exc, UnsafeUrlError):
        return JSONResponse(
            {"error": "unsafe_url", "detail": str(exc)},
            status_code=400,
        )
    if isinstance(exc, (ValueError, ValidationError)):
        return JSONResponse(
            {"error": "invalid_request", "detail": str(exc)},
            status_code=400,
        )
    if isinstance(exc, WebsiteFetchError):
        return JSONResponse(
            {"error": "website_fetch_error", "detail": str(exc)},
            status_code=502,
        )
    logger.exception("Unhandled error in REST endpoint")
    return JSONResponse(
        {"error": "internal_error", "detail": "Internal server error"},
        status_code=500,
    )


def create_asgi_app(service: SmbAuditService | None = None) -> Starlette:
    """Create the combined Starlette ASGI application for Standby, Railway, and tests."""
    owns_service = service is None
    svc = service if service is not None else SmbAuditService()
    mcp = create_mcp_server(service=svc)
    mcp_app = mcp.http_app(
        path="/mcp",
        stateless_http=True,
        transport="streamable-http",
    )

    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with mcp_app.lifespan(app):
            try:
                yield
            finally:
                if owns_service:
                    await svc.aclose()

    async def health_endpoint(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "service": SERVICE_NAME,
                "version": SERVICE_VERSION,
            }
        )

    async def root_endpoint(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "service": SERVICE_NAME,
                "version": SERVICE_VERSION,
                "mcp_endpoint": "/mcp",
                "transport": "streamable-http",
                "health_endpoint": "/health",
                "tools": TOOL_NAMES,
                "rest_endpoints": REST_ENDPOINTS,
                "pricing_usd": EVENT_PRICES_USD,
            }
        )

    async def rest_audit(request: Request) -> JSONResponse:
        auth_err = _check_rest_api_key(request)
        if auth_err is not None:
            return auth_err
        try:
            data = await _read_json_or_query(request)
            clean_url = validate_url(data.get("url"))
            business_name = validate_optional_str(data.get("business_name"), "business_name")
            industry = validate_optional_str(data.get("industry"), "industry")
            inspect_contact_page = _parse_optional_bool(
                data.get("inspect_contact_page"), True, "inspect_contact_page"
            )
            audit = await svc.audit_website(
                url=clean_url,
                business_name=business_name,
                industry=industry,
                inspect_contact_page=inspect_contact_page,
            )
            if not is_valid_audit(audit):
                return JSONResponse(
                    {
                        "error": "empty_result",
                        "detail": f"Empty or incomplete audit returned for {clean_url}",
                    },
                    status_code=404,
                )
            await charge_event(
                "smb-audit",
                count=1,
                request_id=_extract_http_request_id(request),
            )
            return JSONResponse(audit.model_dump(mode="json"))
        except Exception as exc:
            return _error_response(exc)

    async def rest_batch_audit(request: Request) -> JSONResponse:
        auth_err = _check_rest_api_key(request)
        if auth_err is not None:
            return auth_err
        try:
            data = await _read_json_or_query(request)
            clean_urls = validate_urls_list(data.get("urls"), max_count=MAX_MCP_BATCH_URLS)
            industry = validate_optional_str(data.get("industry"), "industry")
            inspect_contact_page = _parse_optional_bool(
                data.get("inspect_contact_page"), True, "inspect_contact_page"
            )
            max_concurrency = _parse_optional_int(
                data.get("max_concurrency"), 8, "max_concurrency"
            )
            if max_concurrency < 1 or max_concurrency > 25:
                raise ValueError("max_concurrency must be between 1 and 25")
            result = await svc.batch_audit_leads(
                urls=clean_urls,
                industry=industry,
                inspect_contact_page=inspect_contact_page,
                max_concurrency=max_concurrency,
            )
            normalized_result, billable_count = normalize_batch_result(result)
            if billable_count > 0:
                await charge_event(
                    "smb-audit",
                    count=billable_count,
                    request_id=_extract_http_request_id(request),
                )
            return JSONResponse(normalized_result)
        except Exception as exc:
            return _error_response(exc)

    async def rest_contacts(request: Request) -> JSONResponse:
        auth_err = _check_rest_api_key(request)
        if auth_err is not None:
            return auth_err
        try:
            data = await _read_json_or_query(request)
            clean_url = validate_url(data.get("url"))
            inspect_contact_page = _parse_optional_bool(
                data.get("inspect_contact_page"), True, "inspect_contact_page"
            )
            result = await svc.extract_contacts(
                url=clean_url,
                inspect_contact_page=inspect_contact_page,
            )
            if not is_valid_contact_extraction(result):
                return JSONResponse(
                    {
                        "error": "empty_result",
                        "detail": f"Empty contact extraction returned for {clean_url}",
                    },
                    status_code=404,
                )
            await charge_event(
                "contact-extract",
                count=1,
                request_id=_extract_http_request_id(request),
            )
            return JSONResponse(result.model_dump(mode="json"))
        except Exception as exc:
            return _error_response(exc)

    async def rest_pitch_brief(request: Request) -> JSONResponse:
        auth_err = _check_rest_api_key(request)
        if auth_err is not None:
            return auth_err
        try:
            data = await _read_json_or_query(request)
            clean_url = validate_url(data.get("url"))
            business_name = validate_optional_str(data.get("business_name"), "business_name")
            industry = validate_optional_str(data.get("industry"), "industry")
            brief = await svc.generate_pitch_brief(
                url=clean_url,
                business_name=business_name,
                industry=industry,
            )
            if not is_valid_pitch_brief(brief):
                return JSONResponse(
                    {
                        "error": "empty_result",
                        "detail": f"Empty pitch brief returned for {clean_url}",
                    },
                    status_code=404,
                )
            await charge_event(
                "pitch-brief",
                count=1,
                request_id=_extract_http_request_id(request),
            )
            return JSONResponse(brief.model_dump(mode="json"))
        except Exception as exc:
            return _error_response(exc)

    routes = [
        Route("/health", health_endpoint, methods=["GET"]),
        Route("/", root_endpoint, methods=["GET"]),
        Route("/api/v1/audit", rest_audit, methods=["POST", "GET"]),
        Route("/api/v1/batch-audit", rest_batch_audit, methods=["POST"]),
        Route("/api/v1/contacts", rest_contacts, methods=["POST", "GET"]),
        Route("/api/v1/pitch-brief", rest_pitch_brief, methods=["POST", "GET"]),
        Mount("/", app=mcp_app),
    ]

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.service = svc
    app.state.mcp = mcp
    return app
