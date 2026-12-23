"""Shared Pydantic data contracts for SMB Lead & Website Gap Audit MCP Server & Apify Actor.

Every detection, contact, tech signal, and opportunity score is derived deterministically
from inspected HTML/HTTP responses with explicit evidence (matched URL, selector, or signature).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ContactInfo(BaseModel):
    """Publicly listed business contact info extracted from website pages."""

    emails: list[str] = Field(default_factory=list)
    phones: list[str] = Field(default_factory=list)
    has_clickable_tel_link: bool = False
    contact_form_detected: bool = False
    contact_page_url: str | None = None
    social_links: dict[str, str] = Field(
        default_factory=dict,
        description="Detected public social profiles keyed by platform (facebook, instagram, linkedin, youtube, tiktok, x, yelp)",
    )


class ConversionCapabilities(BaseModel):
    """Lead capture, booking, and chat capabilities detected on the SMB website."""

    has_online_booking: bool = False
    booking_providers: list[str] = Field(default_factory=list)
    has_chat_widget: bool = False
    chat_providers: list[str] = Field(default_factory=list)
    has_sms_or_text_cta: bool = False
    has_quote_or_estimate_cta: bool = False
    has_after_hours_or_24_7_mention: bool = False


class TechAndSeoSignals(BaseModel):
    """Website stack, tracking pixels, and technical hygiene signals."""

    uses_https: bool = False
    http_status: int | None = None
    final_url: str
    load_time_ms: int | None = None
    has_mobile_viewport: bool = False
    title: str | None = None
    meta_description: str | None = None
    cms_or_platform: list[str] = Field(default_factory=list)
    analytics_and_pixels: list[str] = Field(default_factory=list)
    has_schema_org_local_business: bool = False


class GapEvidence(BaseModel):
    """Concrete, factual agency pitch gap detected on the business website."""

    code: str
    severity: Literal["high", "medium", "low"]
    title: str
    evidence: str
    recommended_service: Literal[
        "ai_voice_receptionist",
        "ai_web_chat_sms",
        "online_booking_automation",
        "lead_tracking_retargeting",
        "website_conversion_refresh",
    ]


class OpportunityScores(BaseModel):
    """Deterministic 0-100 lead qualification scores for AI & automation agencies."""

    ai_voice_fit_score: int = Field(..., ge=0, le=100)
    automation_gap_score: int = Field(..., ge=0, le=100)
    overall_priority_tier: Literal["hot", "warm", "low"]
    primary_recommended_offer: str
    scoring_breakdown: dict[str, int] = Field(default_factory=dict)


class SmbWebsiteAudit(BaseModel):
    """Complete deterministic audit report for a single local SMB website."""

    input_url: str
    normalized_url: str
    domain: str
    business_name_guess: str | None = None
    audited_at: str
    pages_inspected: list[str] = Field(default_factory=list)
    contacts: ContactInfo
    conversion: ConversionCapabilities
    tech_seo: TechAndSeoSignals
    scores: OpportunityScores
    detected_gaps: list[GapEvidence] = Field(default_factory=list)
    factual_outreach_hooks: list[str] = Field(default_factory=list)


class ContactExtractionResult(BaseModel):
    """Lightweight public business contact & social profile extraction result."""

    input_url: str
    normalized_url: str
    domain: str
    business_name_guess: str | None = None
    extracted_at: str
    pages_inspected: list[str] = Field(default_factory=list)
    contacts: ContactInfo


class AgencyPitchBrief(BaseModel):
    """Structured deterministic B2B discovery & outreach brief grounded strictly in website audit facts."""

    domain: str
    business_name: str
    priority_tier: Literal["hot", "warm", "low"]
    ai_voice_fit_score: int
    automation_gap_score: int
    recommended_package: str
    top_verified_gaps: list[GapEvidence]
    cold_email_subject_options: list[str]
    loom_video_talking_points: list[str]
    outreach_opening_lines: list[str]
    contacts: ContactInfo
    audit_summary: dict[str, object] = Field(default_factory=dict)
