"""Integration tests for SMB Lead & Website Gap Audit MCP Server, REST API, Billing, Batch Actor, and Manifests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.testclient import TestClient

from src.billing import EVENT_PRICES_USD, charge_event, is_ppe_enabled
from src.fetcher import WebsiteFetchError
from src.main import VALID_BATCH_MODES, get_server_port, is_server_mode, run_batch
from src.mcp_server import TOOL_NAMES, create_asgi_app
from src.models import (
    AgencyPitchBrief,
    ContactExtractionResult,
    ContactInfo,
    ConversionCapabilities,
    GapEvidence,
    OpportunityScores,
    SmbWebsiteAudit,
    TechAndSeoSignals,
)
from src.service import SmbAuditService
from src.url_guard import UnsafeUrlError

REPO_ROOT = Path(__file__).resolve().parent.parent

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------


def _parse_mcp_response(response: Any) -> dict[str, Any]:
    """Parse either direct JSON or text/event-stream SSE MCP Streamable HTTP responses."""
    ctype = response.headers.get("content-type", "")
    if "application/json" in ctype:
        return response.json()
    if "text/event-stream" in ctype:
        messages: list[dict[str, Any]] = []
        for line in response.text.splitlines():
            if line.startswith("data:"):
                payload = line[len("data:") :].strip()
                if payload:
                    messages.append(json.loads(payload))
        assert messages, f"No SSE data payload in MCP response: {response.text!r}"
        return messages[-1]
    raise AssertionError(f"Unexpected MCP content-type {ctype!r}: {response.text!r}")


def _extract_mcp_tool_json(rpc_payload: dict[str, Any]) -> dict[str, Any]:
    """Extract structured JSON returned by a successful MCP tools/call result."""
    assert "result" in rpc_payload, f"Expected JSON-RPC result, got: {rpc_payload}"
    result = rpc_payload["result"]
    assert not result.get("isError", False), f"Tool returned error: {result}"
    if "structuredContent" in result and isinstance(result["structuredContent"], dict):
        return result["structuredContent"]
    content = result.get("content") or []
    assert content and content[0].get("type") == "text"
    return json.loads(content[0]["text"])


def _is_mcp_error(rpc_payload: dict[str, Any]) -> bool:
    """Return True if a JSON-RPC tools/call response signals an error."""
    if "error" in rpc_payload:
        return True
    result = rpc_payload.get("result")
    return isinstance(result, dict) and bool(result.get("isError"))


def _make_sample_contacts(domain: str = "acmehvac.example") -> ContactInfo:
    return ContactInfo(
        emails=[f"service@{domain}"],
        phones=["(512) 555-0199"],
        has_clickable_tel_link=False,
        contact_form_detected=True,
        contact_page_url=f"https://{domain}/contact",
        social_links={"facebook": f"https://facebook.com/{domain.split('.')[0]}"},
    )


def _make_sample_gap() -> GapEvidence:
    return GapEvidence(
        code="missing_online_booking",
        severity="high",
        title="No self-serve online booking detected",
        evidence="Inspected homepage and /contact; no booking widget or scheduler links found.",
        recommended_service="online_booking_automation",
    )


def _make_sample_audit(
    url: str = "https://acmehvac.example",
    *,
    business_name: str | None = "Acme HVAC & Plumbing",
    voice_score: int = 84,
    tier: str = "hot",
) -> SmbWebsiteAudit:
    clean = url.rstrip("/")
    domain = clean.replace("https://", "").replace("http://", "").split("/")[0]
    return SmbWebsiteAudit(
        input_url=url,
        normalized_url=f"https://{domain}/",
        domain=domain,
        business_name_guess=business_name or f"{domain} LLC",
        audited_at="2026-12-23T15:00:00Z",
        pages_inspected=[f"https://{domain}/", f"https://{domain}/contact"],
        contacts=_make_sample_contacts(domain),
        conversion=ConversionCapabilities(
            has_online_booking=False,
            booking_providers=[],
            has_chat_widget=False,
            chat_providers=[],
            has_sms_or_text_cta=False,
            has_quote_or_estimate_cta=True,
            has_after_hours_or_24_7_mention=True,
        ),
        tech_seo=TechAndSeoSignals(
            uses_https=True,
            http_status=200,
            final_url=f"https://{domain}/",
            load_time_ms=340,
            has_mobile_viewport=True,
            title="Acme HVAC - 24/7 Emergency Heating & Cooling",
            meta_description="Trusted local HVAC repairs.",
            cms_or_platform=["WordPress"],
            analytics_and_pixels=["Google Analytics 4"],
            has_schema_org_local_business=False,
        ),
        scores=OpportunityScores(
            ai_voice_fit_score=voice_score,
            automation_gap_score=78,
            overall_priority_tier=tier,  # type: ignore[arg-type]
            primary_recommended_offer="24/7 AI Voice Receptionist + Missed-Call Text-Back",
            scoring_breakdown={
                "after_hours_demand": 25,
                "missing_online_booking": 25,
                "missing_chat_widget": 19,
                "phone_present_without_tel_link": 15,
            },
        ),
        detected_gaps=[_make_sample_gap()],
        factual_outreach_hooks=[
            f"Noticed {domain} advertises 24/7 service without online booking or chat capture."
        ],
    )


def _make_sample_contact_result(url: str = "https://acmehvac.example") -> ContactExtractionResult:
    clean = url.rstrip("/")
    domain = clean.replace("https://", "").replace("http://", "").split("/")[0]
    return ContactExtractionResult(
        input_url=url,
        normalized_url=f"https://{domain}/",
        domain=domain,
        business_name_guess="Acme HVAC & Plumbing",
        extracted_at="2026-12-23T15:00:00Z",
        pages_inspected=[f"https://{domain}/", f"https://{domain}/contact"],
        contacts=_make_sample_contacts(domain),
    )


def _make_sample_pitch_brief(
    url: str = "https://acmehvac.example",
    business_name: str | None = None,
) -> AgencyPitchBrief:
    clean = url.rstrip("/")
    domain = clean.replace("https://", "").replace("http://", "").split("/")[0]
    return AgencyPitchBrief(
        domain=domain,
        business_name=business_name or "Acme HVAC & Plumbing",
        priority_tier="hot",
        ai_voice_fit_score=84,
        automation_gap_score=78,
        recommended_package="24/7 AI Voice Receptionist + Online Booking Automation",
        top_verified_gaps=[_make_sample_gap()],
        cold_email_subject_options=[
            f"Quick question about after-hours calls on {domain}",
            f"Missed-call booking gap on {domain}",
        ],
        loom_video_talking_points=[
            "Show homepage 24/7 emergency promise with no self-serve booking option.",
            "Demonstrate non-clickable phone number on mobile header.",
        ],
        outreach_opening_lines=[
            f"I just reviewed {domain} and saw you offer 24/7 HVAC service without online booking or chat."
        ],
        contacts=_make_sample_contacts(domain),
        audit_summary={"pages_inspected": 2, "cms": ["WordPress"]},
    )


def _build_mock_service() -> MagicMock:
    """Create a realistic mocked SmbAuditService matching the exact public interface."""
    svc = MagicMock(spec=SmbAuditService)

    async def _audit_website(
        url: str,
        business_name: str | None = None,
        industry: str | None = None,
        inspect_contact_page: bool = True,
    ) -> SmbWebsiteAudit:
        if "127.0.0.1" in url or "169.254.169.254" in url or "unsafe" in url:
            raise UnsafeUrlError(f"Blocked private/unsafe URL: {url}")
        if "down.example" in url or "timeout" in url:
            raise WebsiteFetchError(f"Connection timed out fetching {url}")
        if "empty.example" in url:
            return SmbWebsiteAudit(
                input_url=url,
                normalized_url="",
                domain="",
                audited_at="2026-12-23T15:00:00Z",
                pages_inspected=[],
                contacts=ContactInfo(),
                conversion=ConversionCapabilities(),
                tech_seo=TechAndSeoSignals(final_url=""),
                scores=OpportunityScores(
                    ai_voice_fit_score=0,
                    automation_gap_score=0,
                    overall_priority_tier="low",
                    primary_recommended_offer="",
                ),
            )
        return _make_sample_audit(url=url, business_name=business_name)

    async def _batch_audit_leads(
        urls: list[str],
        industry: str | None = None,
        inspect_contact_page: bool = True,
        max_concurrency: int = 8,
    ) -> dict[str, Any]:
        audits: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        hot_count = 0
        warm_count = 0
        low_count = 0
        for idx, u in enumerate(urls):
            if "127.0.0.1" in u or "unsafe" in u:
                failed.append({"url": u, "error": f"Blocked private/unsafe URL: {u}"})
                continue
            if "down.example" in u or "fail" in u:
                failed.append({"url": u, "error": f"HTTP 503 fetching {u}"})
                continue
            tier = "hot" if idx % 2 == 0 else "warm"
            score = 84 if tier == "hot" else 58
            if tier == "hot":
                hot_count += 1
            else:
                warm_count += 1
            audit = _make_sample_audit(url=u, voice_score=score, tier=tier)
            audits.append(audit.model_dump(mode="json"))

        return {
            "requested_count": len(urls),
            "audited_count": len(audits),
            "failed_count": len(failed),
            "hot_count": hot_count,
            "warm_count": warm_count,
            "low_count": low_count,
            "audits": audits,
            "failed": failed,
        }

    async def _extract_contacts(
        url: str,
        inspect_contact_page: bool = True,
    ) -> ContactExtractionResult:
        if "127.0.0.1" in url or "unsafe" in url:
            raise UnsafeUrlError(f"Blocked private/unsafe URL: {url}")
        if "down.example" in url:
            raise WebsiteFetchError(f"Failed to fetch {url}")
        return _make_sample_contact_result(url=url)

    async def _generate_pitch_brief(
        url: str,
        business_name: str | None = None,
        industry: str | None = None,
    ) -> AgencyPitchBrief:
        if "127.0.0.1" in url or "unsafe" in url:
            raise UnsafeUrlError(f"Blocked private/unsafe URL: {url}")
        if "down.example" in url:
            raise WebsiteFetchError(f"Failed to fetch {url}")
        return _make_sample_pitch_brief(url=url, business_name=business_name)

    svc.audit_website = AsyncMock(side_effect=_audit_website)
    svc.batch_audit_leads = AsyncMock(side_effect=_batch_audit_leads)
    svc.extract_contacts = AsyncMock(side_effect=_extract_contacts)
    svc.generate_pitch_brief = AsyncMock(side_effect=_generate_pitch_brief)
    svc.aclose = AsyncMock()
    return svc


# ---------------------------------------------------------------------------
# 1. Health & Root Endpoints (Starlette TestClient)
# ---------------------------------------------------------------------------


def test_health_and_root_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMB_AUDIT_API_KEY", "agency-secret-token")
    app = create_asgi_app(service=_build_mock_service())

    with TestClient(app) as client:
        r_health = client.get("/health")
        assert r_health.status_code == 200
        body_health = r_health.json()
        assert body_health["status"] == "ok"
        assert body_health["service"] == "smb-lead-audit-mcp"

        r_root = client.get("/")
        assert r_root.status_code == 200
        body_root = r_root.json()
        assert body_root["status"] == "ok"
        assert body_root["mcp_endpoint"] == "/mcp"
        assert body_root["transport"] == "streamable-http"
        assert set(body_root["tools"]) == set(TOOL_NAMES)
        assert body_root["pricing_usd"] == EVENT_PRICES_USD


# ---------------------------------------------------------------------------
# 2. MCP Streamable HTTP: initialize, tools/list, tools/call & Standby Headers
# ---------------------------------------------------------------------------


def test_mcp_tools_list_returns_all_four_tools_with_schemas() -> None:
    app = create_asgi_app(service=_build_mock_service())

    with TestClient(app) as client:
        r_init = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "qa-client", "version": "1.0"},
                },
            },
        )
        assert r_init.status_code == 200
        assert "result" in _parse_mcp_response(r_init)

        r_list = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert r_list.status_code == 200
        tools = _parse_mcp_response(r_list)["result"]["tools"]
        by_name = {t["name"]: t for t in tools}

        assert set(by_name.keys()) == {
            "audit_smb_website",
            "batch_audit_leads",
            "extract_business_contacts",
            "generate_agency_pitch_brief",
        }
        for name, tool in by_name.items():
            assert tool.get("description"), f"Tool {name} missing description"
            schema = tool.get("inputSchema")
            assert isinstance(schema, dict) and schema.get("type") == "object"
            assert isinstance(schema.get("properties"), dict) and len(schema["properties"]) >= 1

        assert "url" in by_name["audit_smb_website"]["inputSchema"]["required"]
        assert "urls" in by_name["batch_audit_leads"]["inputSchema"]["required"]
        assert "url" in by_name["extract_business_contacts"]["inputSchema"]["required"]
        assert "url" in by_name["generate_agency_pitch_brief"]["inputSchema"]["required"]


def test_mcp_tools_call_all_four_tools_and_request_id_forwarding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    monkeypatch.setattr("src.mcp_server.charge_event", charge_spy)

    app = create_asgi_app(service=_build_mock_service())

    cases = [
        (
            "audit_smb_website",
            {
                "url": "https://acmehvac.example",
                "business_name": "Acme HVAC",
                "industry": "hvac",
                "inspect_contact_page": True,
            },
            "smb-audit",
            1,
            {"X-Actor-Request-ID": "req-standby-001"},
            "req-standby-001",
        ),
        (
            "batch_audit_leads",
            {
                "urls": ["https://a-hvac.example", "https://b-dental.example"],
                "industry": "hvac",
                "inspect_contact_page": True,
            },
            "smb-audit",
            2,
            {"X-Apify-Request-Id": "req-standby-002"},
            "req-standby-002",
        ),
        (
            "extract_business_contacts",
            {
                "url": "https://acmehvac.example",
                "inspect_contact_page": True,
            },
            "contact-extract",
            1,
            {"X-Actor-Request-ID": "req-standby-003"},
            "req-standby-003",
        ),
        (
            "generate_agency_pitch_brief",
            {
                "url": "https://acmehvac.example",
                "business_name": "Acme HVAC",
                "industry": "hvac",
            },
            "pitch-brief",
            1,
            {"X-Actor-Request-ID": "req-standby-004"},
            "req-standby-004",
        ),
    ]

    with TestClient(app) as client:
        for idx, (tool_name, args, expected_event, expected_count, extra_hdr, expected_req_id) in enumerate(
            cases, start=10
        ):
            charge_spy.reset_mock()
            headers = {**MCP_HEADERS, **extra_hdr}
            resp = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": args},
                },
            )
            assert resp.status_code == 200
            payload = _extract_mcp_tool_json(_parse_mcp_response(resp))
            assert isinstance(payload, dict)

            charge_spy.assert_awaited_once_with(
                expected_event,
                count=expected_count,
                request_id=expected_req_id,
            )


def test_mcp_zero_charges_on_ssrf_fetch_validation_and_empty_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    monkeypatch.setattr("src.mcp_server.charge_event", charge_spy)

    app = create_asgi_app(service=_build_mock_service())

    error_calls = [
        ("audit_smb_website", {"url": "http://127.0.0.1/admin"}),
        ("audit_smb_website", {"url": "http://169.254.169.254/latest/meta-data/"}),
        ("audit_smb_website", {"url": "https://down.example"}),
        ("audit_smb_website", {"url": "https://empty.example"}),
        ("audit_smb_website", {"url": "   "}),
        ("extract_business_contacts", {"url": "http://127.0.0.1/"}),
        ("extract_business_contacts", {"url": "https://down.example"}),
        ("generate_agency_pitch_brief", {"url": "http://127.0.0.1/"}),
        ("generate_agency_pitch_brief", {"url": "https://down.example"}),
        ("batch_audit_leads", {"urls": []}),
        ("batch_audit_leads", {"urls": [f"https://site-{i}.example" for i in range(51)]}),
    ]

    with TestClient(app) as client:
        for idx, (tool_name, args) in enumerate(error_calls, start=100):
            resp = client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": args},
                },
            )
            assert resp.status_code == 200
            rpc = _parse_mcp_response(resp)
            assert _is_mcp_error(rpc), f"Expected error for {tool_name}({args}), got {rpc}"

    charge_spy.assert_not_awaited()


def test_mcp_batch_audit_partial_and_all_fail_exact_billing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    monkeypatch.setattr("src.mcp_server.charge_event", charge_spy)

    app = create_asgi_app(service=_build_mock_service())

    with TestClient(app) as client:
        # 2 succeed + 1 fails => strictly count=2
        resp_partial = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "X-Actor-Request-ID": "req-partial-2of3"},
            json={
                "jsonrpc": "2.0",
                "id": 201,
                "method": "tools/call",
                "params": {
                    "name": "batch_audit_leads",
                    "arguments": {
                        "urls": [
                            "https://good-1.example",
                            "https://down.example",
                            "https://good-2.example",
                        ],
                        "industry": "roofing",
                    },
                },
            },
        )
        assert resp_partial.status_code == 200
        data_partial = _extract_mcp_tool_json(_parse_mcp_response(resp_partial))
        assert data_partial["requested_count"] == 3
        assert data_partial["audited_count"] == 2
        assert data_partial["failed_count"] == 1
        charge_spy.assert_awaited_once_with(
            "smb-audit",
            count=2,
            request_id="req-partial-2of3",
        )

        # All fail => 0 charges (charge_event NOT called at all)
        charge_spy.reset_mock()
        resp_all_fail = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "X-Actor-Request-ID": "req-all-fail"},
            json={
                "jsonrpc": "2.0",
                "id": 202,
                "method": "tools/call",
                "params": {
                    "name": "batch_audit_leads",
                    "arguments": {
                        "urls": [
                            "http://127.0.0.1/secret",
                            "https://down.example",
                        ]
                    },
                },
            },
        )
        assert resp_all_fail.status_code == 200
        data_all_fail = _extract_mcp_tool_json(_parse_mcp_response(resp_all_fail))
        assert data_all_fail["audited_count"] == 0
        assert data_all_fail["failed_count"] == 2
        charge_spy.assert_not_awaited()


# ---------------------------------------------------------------------------
# 3. REST Endpoints & Bearer Auth (SMB_AUDIT_API_KEY)
# ---------------------------------------------------------------------------


def test_rest_bearer_auth_and_all_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMB_AUDIT_API_KEY", "top-secret-agency-key")
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    monkeypatch.setattr("src.mcp_server.charge_event", charge_spy)

    app = create_asgi_app(service=_build_mock_service())
    auth_headers = {
        "Authorization": "Bearer top-secret-agency-key",
        "X-Actor-Request-ID": "req-rest-001",
    }

    with TestClient(app) as client:
        # Missing & invalid Bearer token -> 401 and 0 charges
        assert client.post("/api/v1/audit", json={"url": "https://acmehvac.example"}).status_code == 401
        assert (
            client.post(
                "/api/v1/audit",
                headers={"Authorization": "Bearer wrong-key"},
                json={"url": "https://acmehvac.example"},
            ).status_code
            == 401
        )
        assert client.post("/api/v1/batch-audit", json={"urls": ["https://acmehvac.example"]}).status_code == 401
        assert client.post("/api/v1/contacts", json={"url": "https://acmehvac.example"}).status_code == 401
        assert client.post("/api/v1/pitch-brief", json={"url": "https://acmehvac.example"}).status_code == 401
        charge_spy.assert_not_awaited()

        # Valid POST /api/v1/audit
        r_audit = client.post(
            "/api/v1/audit",
            headers=auth_headers,
            json={"url": "https://acmehvac.example", "industry": "hvac"},
        )
        assert r_audit.status_code == 200
        assert r_audit.json()["domain"] == "acmehvac.example"
        charge_spy.assert_awaited_once_with("smb-audit", count=1, request_id="req-rest-001")

        # Valid POST /api/v1/batch-audit (2 succeed + 1 fail -> count=2)
        charge_spy.reset_mock()
        r_batch = client.post(
            "/api/v1/batch-audit",
            headers=auth_headers,
            json={"urls": ["https://ok1.example", "https://down.example", "https://ok2.example"]},
        )
        assert r_batch.status_code == 200
        assert r_batch.json()["audited_count"] == 2
        assert r_batch.json()["failed_count"] == 1
        charge_spy.assert_awaited_once_with("smb-audit", count=2, request_id="req-rest-001")

        # Valid POST /api/v1/contacts
        charge_spy.reset_mock()
        r_contacts = client.post(
            "/api/v1/contacts",
            headers=auth_headers,
            json={"url": "https://acmehvac.example"},
        )
        assert r_contacts.status_code == 200
        assert r_contacts.json()["contacts"]["emails"] == ["service@acmehvac.example"]
        charge_spy.assert_awaited_once_with("contact-extract", count=1, request_id="req-rest-001")

        # Valid POST /api/v1/pitch-brief
        charge_spy.reset_mock()
        r_pitch = client.post(
            "/api/v1/pitch-brief",
            headers=auth_headers,
            json={"url": "https://acmehvac.example", "business_name": "Acme HVAC"},
        )
        assert r_pitch.status_code == 200
        assert r_pitch.json()["business_name"] == "Acme HVAC"
        charge_spy.assert_awaited_once_with("pitch-brief", count=1, request_id="req-rest-001")

        # Error mapping without charging: SSRF -> 400, WebsiteFetchError -> 502
        charge_spy.reset_mock()
        r_ssrf = client.post(
            "/api/v1/audit",
            headers=auth_headers,
            json={"url": "http://127.0.0.1/internal"},
        )
        assert r_ssrf.status_code == 400
        assert r_ssrf.json()["error"] == "unsafe_url"

        r_fetch_err = client.post(
            "/api/v1/audit",
            headers=auth_headers,
            json={"url": "https://down.example"},
        )
        assert r_fetch_err.status_code == 502
        assert r_fetch_err.json()["error"] == "website_fetch_error"
        charge_spy.assert_not_awaited()


# ---------------------------------------------------------------------------
# 4. Billing Unit Tests (src/billing.py)
# ---------------------------------------------------------------------------


async def test_billing_standalone_and_apify_ppe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACTOR_TEST_PAY_PER_EVENT", raising=False)
    monkeypatch.setattr("src.billing.Actor.is_at_home", lambda: False)
    assert is_ppe_enabled() is False

    res_standalone = await charge_event("smb-audit", count=2)
    assert res_standalone == {
        "charged": False,
        "mode": "standalone",
        "event_name": "smb-audit",
        "count": 2,
        "unit_price_usd": 0.015,
    }

    # Enable Apify PPE test mode
    monkeypatch.setenv("ACTOR_TEST_PAY_PER_EVENT", "true")
    assert is_ppe_enabled() is True

    actor_charge_mock = AsyncMock(
        return_value=SimpleNamespace(charged_count=3, event_charge_limit_reached=False)
    )
    monkeypatch.setattr("src.billing.Actor.charge", actor_charge_mock)

    res_ppe = await charge_event(
        "pitch-brief",
        count=3,
        idempotency_key="idem-123",
        request_id="req-999",
    )
    actor_charge_mock.assert_awaited_once_with(
        event_name="pitch-brief",
        count=3,
        idempotency_key="idem-123",
        request_id="req-999",
    )
    assert res_ppe["charged"] is True
    assert res_ppe["mode"] == "apify_ppe"
    assert res_ppe["charged_count"] == 3
    assert res_ppe["total_usd"] == 0.06

    with pytest.raises(ValueError, match="Unknown billable event"):
        await charge_event("unknown-event")
    with pytest.raises(ValueError, match="count must be an integer >= 1"):
        await charge_event("smb-audit", count=0)
    with pytest.raises(ValueError, match="count must be an integer >= 1"):
        await charge_event("smb-audit", count=True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 5. Apify Batch Actor Mode (All 4 Modes + Large Lists + Server Mode Env)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "expected_event"),
    [
        ("audit_website", "smb-audit"),
        ("batch_audit", "smb-audit"),
        ("extract_contacts", "contact-extract"),
        ("pitch_brief", "pitch-brief"),
    ],
)
async def test_apify_batch_mode_all_four_modes_and_partial_failures(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    expected_event: str,
) -> None:
    pushed: list[dict[str, Any]] = []
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})

    monkeypatch.setattr("src.main.charge_event", charge_spy)
    monkeypatch.setattr(
        "src.main.Actor.get_input",
        AsyncMock(
            return_value={
                "mode": mode,
                "urls": [
                    "https://good-one.example",
                    "https://down.example",
                    "https://good-two.example",
                ],
                "industry": "hvac",
                "inspect_contact_page": True,
                "max_concurrency": 4,
            }
        ),
    )
    monkeypatch.setattr(
        "src.main.Actor.push_data",
        AsyncMock(side_effect=lambda item: pushed.append(item)),
    )
    fail_spy = AsyncMock()
    monkeypatch.setattr("src.main.Actor.fail", fail_spy)

    items = await run_batch(service=_build_mock_service())

    fail_spy.assert_not_awaited()
    assert len(items) == 3
    assert len(pushed) == 3
    # Strictly 2 successful sites billed, 1 failed site pushed with charged=False
    assert charge_spy.await_count == 2
    for call in charge_spy.await_args_list:
        assert call.args == (expected_event,)
        assert call.kwargs == {"count": 1}

    failed_items = [item for item in pushed if item.get("charged") is False]
    assert len(failed_items) == 1
    assert failed_items[0]["url"] == "https://down.example"


async def test_apify_batch_mode_supports_more_than_50_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    urls_60 = [f"https://lead-{i}.example" for i in range(60)]
    pushed: list[dict[str, Any]] = []
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})

    monkeypatch.setattr("src.main.charge_event", charge_spy)
    monkeypatch.setattr(
        "src.main.Actor.get_input",
        AsyncMock(return_value={"mode": "batch_audit", "urls": urls_60, "max_concurrency": 10}),
    )
    monkeypatch.setattr(
        "src.main.Actor.push_data",
        AsyncMock(side_effect=lambda item: pushed.append(item)),
    )

    items = await run_batch(service=_build_mock_service())
    assert len(items) == 60
    assert len(pushed) == 60
    assert charge_spy.await_count == 60


async def test_apify_batch_mode_invalid_mode_and_empty_urls_fail_without_charging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charge_spy = AsyncMock()
    fail_spy = AsyncMock()
    monkeypatch.setattr("src.main.charge_event", charge_spy)
    monkeypatch.setattr("src.main.Actor.fail", fail_spy)

    monkeypatch.setattr(
        "src.main.Actor.get_input",
        AsyncMock(return_value={"mode": "bogus_mode", "urls": ["https://example.com"]}),
    )
    assert await run_batch(service=_build_mock_service()) == []
    assert fail_spy.await_count == 1

    monkeypatch.setattr(
        "src.main.Actor.get_input",
        AsyncMock(return_value={"mode": "batch_audit", "urls": []}),
    )
    assert await run_batch(service=_build_mock_service()) == []
    assert fail_spy.await_count == 2
    charge_spy.assert_not_awaited()


def test_server_mode_and_port_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "APIFY_META_ORIGIN",
        "SMB_AUDIT_SERVER_MODE",
        "SMB_AUDIT_BATCH_MODE",
        "PORT",
        "APIFY_CONTAINER_PORT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("src.main.Actor.is_at_home", lambda: False)

    assert is_server_mode() is False
    assert get_server_port() == 3000

    monkeypatch.setenv("APIFY_META_ORIGIN", "STANDBY")
    monkeypatch.setenv("APIFY_CONTAINER_PORT", "4321")
    assert is_server_mode() is True
    assert get_server_port() == 4321

    monkeypatch.delenv("APIFY_META_ORIGIN")
    monkeypatch.delenv("APIFY_CONTAINER_PORT")
    monkeypatch.setenv("PORT", "8080")
    assert is_server_mode() is True
    assert get_server_port() == 8080

    monkeypatch.setenv("SMB_AUDIT_BATCH_MODE", "true")
    assert is_server_mode() is False


# ---------------------------------------------------------------------------
# 6. Config, Manifest, Billing Parity, README & n8n Template Validation
# ---------------------------------------------------------------------------


def test_actor_manifests_and_billing_parity() -> None:
    actor_json = json.loads((REPO_ROOT / ".actor" / "actor.json").read_text())
    assert actor_json["actorSpecification"] == 1
    assert actor_json["name"] == "smb-lead-audit-mcp"
    assert actor_json["usesStandbyMode"] is True
    assert actor_json["minMemoryMbytes"] == 512
    assert actor_json["maxMemoryMbytes"] == 1024
    assert actor_json["dockerfile"] == "../Dockerfile"
    assert actor_json["readme"] == "../README.md"
    assert actor_json["input"] == "./input_schema.json"
    assert actor_json["webServerMcpPath"] == "/mcp"

    ppe_json = json.loads((REPO_ROOT / ".actor" / "pay_per_event.json").read_text())
    assert set(ppe_json.keys()) == set(EVENT_PRICES_USD.keys())
    for event_name, expected_price in EVENT_PRICES_USD.items():
        assert ppe_json[event_name]["eventPriceUsd"] == pytest.approx(expected_price)
        assert ppe_json[event_name]["eventTitle"]
        assert ppe_json[event_name]["eventDescription"]

    input_schema = json.loads((REPO_ROOT / ".actor" / "input_schema.json").read_text())
    props = input_schema["properties"]
    assert set(props["mode"]["enum"]) == set(VALID_BATCH_MODES)
    assert props["urls"]["editor"] == "stringList"
    assert len(props["urls"]["prefill"]) >= 1
    assert "industry" in props
    assert "inspect_contact_page" in props
    assert "max_concurrency" in props

    server_json = json.loads((REPO_ROOT / "server.json").read_text())
    assert server_json["name"] == "io.github.rajsrinivasan-ai/smb-lead-audit-mcp"
    assert server_json["websiteUrl"] == "https://apify.com/raj_smb/smb-lead-audit-mcp"
    assert server_json["remotes"][0]["url"] == "https://raj-smb--smb-lead-audit-mcp.apify.actor/mcp"

    glama_json = json.loads((REPO_ROOT / "glama.json").read_text())
    assert glama_json["maintainers"] == ["rajsrinivasan-ai"]

    railway_json = json.loads((REPO_ROOT / "railway.json").read_text())
    assert railway_json["deploy"]["healthcheckPath"] == "/health"

    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    assert "FROM apify/actor-python:3.13" in dockerfile
    assert 'CMD ["python", "-m", "src.main"]' in dockerfile

    ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "pytest" in ci_yml

    readme = (REPO_ROOT / "README.md").read_text()
    assert r"\$" not in readme, "README.md must use plain $ in Markdown, not backslash-escaped \\$"
    assert "$0.015" in readme
    assert "$0.008" in readme
    assert "$0.02" in readme
    assert "https://raj-smb--smb-lead-audit-mcp.apify.actor/mcp" in readme
    assert "raj_smb~smb-lead-audit-mcp" in readme


def test_n8n_agency_template_validity() -> None:
    template_path = REPO_ROOT / "templates" / "n8n-smb-agency-lead-qualifier.json"
    workflow = json.loads(template_path.read_text())

    nodes = workflow["nodes"]
    assert isinstance(nodes, list) and len(nodes) >= 7
    node_names = {n["name"] for n in nodes}

    sticky_notes = [n for n in nodes if n["type"] == "n8n-nodes-base.stickyNote"]
    assert len(sticky_notes) == 2

    http_nodes = [n for n in nodes if n["type"] == "n8n-nodes-base.httpRequest"]
    urls = {n["parameters"]["url"] for n in http_nodes}
    assert "https://api.apify.com/v2/acts/raj_smb~smb-lead-audit-mcp/run-sync-get-dataset-items" in urls
    assert "https://api.resend.com/emails" in urls

    if_nodes = [n for n in nodes if n["type"] == "n8n-nodes-base.if"]
    assert len(if_nodes) == 1
    cond = if_nodes[0]["parameters"]["conditions"]["conditions"][0]
    assert "ai_voice_fit_score" in cond["leftValue"]
    assert cond["rightValue"] == 65
    assert cond["operator"]["operation"] == "gte"

    # Verify every connection references existing nodes
    connections = workflow["connections"]
    for src_name, mapping in connections.items():
        assert src_name in node_names, f"Unknown source node in connections: {src_name}"
        for branch in mapping.get("main", []):
            for edge in branch:
                assert edge["node"] in node_names, f"Unknown target node: {edge['node']}"


def test_real_service_batch_shape_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify MCP batch_audit_leads handles real SmbAuditService's succeeded_count/tier_counts payload."""
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    monkeypatch.setattr("src.mcp_server.charge_event", charge_spy)

    svc = MagicMock(spec=SmbAuditService)
    sample_audit = _make_sample_audit("https://realshape.example").model_dump(mode="json")
    svc.batch_audit_leads = AsyncMock(
        return_value={
            "total_submitted": 2,
            "total_unique": 2,
            "succeeded_count": 1,
            "failed_count": 1,
            "tier_counts": {"hot": 1, "warm": 0, "low": 0},
            "audits": [sample_audit],
            "failed": [{"input_url": "http://127.0.0.1/", "error_type": "UnsafeUrlError", "error": "blocked"}],
        }
    )
    svc.aclose = AsyncMock()

    app = create_asgi_app(service=svc)
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "X-Actor-Request-ID": "req-real-shape"},
            json={
                "jsonrpc": "2.0",
                "id": 901,
                "method": "tools/call",
                "params": {
                    "name": "batch_audit_leads",
                    "arguments": {
                        "urls": ["https://realshape.example", "http://127.0.0.1/"],
                    },
                },
            },
        )
        assert resp.status_code == 200
        data = _extract_mcp_tool_json(_parse_mcp_response(resp))
        assert data["requested_count"] == 2
        assert data["audited_count"] == 1
        assert data["failed_count"] == 1
        assert data["hot_count"] == 1
        charge_spy.assert_awaited_once_with("smb-audit", count=1, request_id="req-real-shape")

