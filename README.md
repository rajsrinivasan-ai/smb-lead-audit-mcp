# SMB Lead & Website Gap Audit MCP Server & Apify Actor (`smb-lead-audit-mcp`)

[![smb-lead-audit-mcp MCP server](https://glama.ai/mcp/servers/rajsrinivasan-ai/smb-lead-audit-mcp/badges/score.svg)](https://glama.ai/mcp/servers/rajsrinivasan-ai/smb-lead-audit-mcp)

**Turn raw Google Maps, Apollo, and Clay local business lists into evidence-backed AI Voice Receptionist, Web Chat, and Booking Automation prospects in seconds.**

> **Built for AI Voice & Automation Agencies (HVAC, Dental, Plumbing, Roofing, Medspa, Legal & Home Services). Zero hallucinated audits — every gap, contact, tech signal, and 0–100 score comes deterministically from live inspected HTML.**

### Try Online on Glama
Browse all 4 tools, inspect the server's quality score, or test it directly in your browser using [MCP Inspector](https://glama.ai/mcp/inspector) via the [Glama MCP server listing](https://glama.ai/mcp/servers/rajsrinivasan-ai/smb-lead-audit-mcp).

---

## Why Agencies Use `smb-lead-audit-mcp` Instead of Generic Scrapers or LLM Guesswork

Cold outreach fails when you pitch "AI automation" blindly. Local business owners reply when you point to **specific, verifiable revenue leaks on their own website** — like advertising 24/7 emergency HVAC service with zero online booking, no chat/SMS widget, and a non-clickable phone number on mobile.

`smb-lead-audit-mcp` inspects each prospect's homepage (and optionally its `/contact` page) deterministically and returns structured agency intelligence:

- **Conversion & Lead-Leak Detection:** Identifies 30+ online booking engines (ServiceTitan, Housecall Pro, Jobber, Calendly, NexHealth, Zocdoc, Mindbody, Boulevard, Square, Acuity, OpenTable, etc.), live/AI chat widgets (Podium, Birdeye, Intercom, Drift, Crisp, Tawk.to, HubSpot, Zendesk, LeadConnector/GoHighLevel), SMS/text CTAs, quote/estimate CTAs, and 24/7 or after-hours messaging.
- **Public Contact & Social Discovery:** Extracts publicly listed emails, phone numbers, clickable `tel:` link status, contact forms, contact page URLs, and social links (Facebook, Instagram, LinkedIn, YouTube, TikTok, X, Yelp).
- **Tech Stack & SEO Hygiene Signals:** Checks HTTPS, HTTP status, load time, mobile viewport, CMS/platform (WordPress, Wix, Squarespace, Webflow, Shopify, GoHighLevel, Duda), tracking pixels (GA4, GTM, Meta Pixel, Google Ads, TikTok Pixel, CallRail), and `LocalBusiness` JSON-LD schema.
- **Deterministic 0–100 Qualification Scores:** Outputs `ai_voice_fit_score`, `automation_gap_score`, `overall_priority_tier` (`hot`, `warm`, `low`), `primary_recommended_offer`, and an explicit `scoring_breakdown`.
- **Evidence-Backed Agency Pitch Briefs:** Generates structured `GapEvidence` records, cold email subject lines, Loom audit video talking points, and factual outreach opening lines grounded strictly in inspected HTML facts.

---

## Available MCP Tools & Transparent Pay-Per-Event Pricing

| MCP Tool | What It Does | Pay-Per-Event Price |
| --- | --- | --- |
| `audit_smb_website` | Full deterministic website gap audit for a single local SMB (contacts, conversion capabilities, tech/SEO, GapEvidence, 0–100 scores, outreach hooks). | **$0.015** (`smb-audit`) |
| `batch_audit_leads` | Concurrently audit and qualify 1 to 50 local SMB prospect URLs in one MCP call with hot/warm/low summary counts. | **$0.015** per audited site (`smb-audit`) |
| `extract_business_contacts` | Lightweight public email, phone, clickable `tel:`, contact form, and social profile extraction from homepage + contact page. | **$0.008** (`contact-extract`) |
| `generate_agency_pitch_brief` | Complete deterministic B2B agency outreach brief: recommended package, top verified gaps, cold email subjects, Loom talking points, and opening lines. | **$0.02** (`pitch-brief`) |

### Security & Fair-Billing Guarantee

- **Built-In SSRF Protection:** Blocks private/RFC1918 IP ranges, loopback (`127.0.0.1`, `::1`), cloud metadata endpoints (`169.254.169.254`), non-HTTP(S) schemes, unsafe redirects, and oversized payloads before any network fetch completes.
- **Strict Fair Billing — Zero Charges on Failures:** Pay-Per-Event charges fire **only after** a website is successfully fetched, parsed, and verified as non-empty. SSRF-blocked URLs (`UnsafeUrlError`), unreachable/timed-out sites (`WebsiteFetchError`), invalid input (`ValueError`), and failed URLs inside a batch run are **never charged**. If 2 of 3 sites in a batch succeed, you are charged strictly `count=2`; if all fail, you are charged `$0.00`.

---

## Quickstart: Connect via MCP (Apify Standby)

Your Apify Standby Streamable HTTP MCP endpoint is:

```text
https://raj-smb--smb-lead-audit-mcp.apify.actor/mcp
```

Authenticate using your Apify API token via `Authorization: Bearer <APIFY_API_TOKEN>`.

### 1. Claude Desktop

Add to your `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "smb-lead-audit": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://raj-smb--smb-lead-audit-mcp.apify.actor/mcp",
        "--header",
        "Authorization: Bearer ${APIFY_API_TOKEN}"
      ],
      "env": {
        "APIFY_API_TOKEN": "apify_api_YOUR_TOKEN_HERE"
      }
    }
  }
}
```

### 2. Cursor

Add to `.cursor/mcp.json` (project) or `~/.cursor/mcp.json` (global):

```json
{
  "mcpServers": {
    "smb-lead-audit": {
      "url": "https://raj-smb--smb-lead-audit-mcp.apify.actor/mcp",
      "headers": {
        "Authorization": "Bearer apify_api_YOUR_TOKEN_HERE"
      }
    }
  }
}
```

### 3. n8n MCP Client & Ready-to-Import Agency Lead Qualifier Workflow

**Option A — Live AI Agent (n8n MCP Client Tool node):**
- **Streamable HTTP Endpoint:** `https://raj-smb--smb-lead-audit-mcp.apify.actor/mcp`
- **Authentication:** Header Auth -> `Authorization: Bearer apify_api_YOUR_TOKEN_HERE`

**Option B — Automated Weekly Hot Prospects Digest (Resend Email):**
Import [templates/n8n-smb-agency-lead-qualifier.json](./templates/n8n-smb-agency-lead-qualifier.json) directly into n8n. Set `APIFY_API_TOKEN`, `RESEND_API_KEY`, `DIGEST_FROM_EMAIL`, and `DIGEST_TO_EMAIL`, paste your prospect URLs into **Prospect URLs Config**, and run — n8n automatically audits the list, filters for `scores.ai_voice_fit_score >= 65`, and emails a formatted HTML outreach digest via Resend.

---

## Quickstart: Apify Batch API (`curl`)

Batch mode supports URL lists of **any size** and pushes each audited SMB as an individual Apify Dataset item (ready for CSV/JSON export, Clay, GoHighLevel, HubSpot, or n8n).

### Batch Audit a List of Local SMB Prospects (`$0.015` per audited site)

```bash
curl -X POST "https://api.apify.com/v2/acts/raj_smb~smb-lead-audit-mcp/run-sync-get-dataset-items?token=${APIFY_API_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "batch_audit",
    "industry": "hvac",
    "inspect_contact_page": true,
    "max_concurrency": 8,
    "urls": [
      "https://example.com",
      "https://example.org"
    ]
  }'
```

### Generate an Agency Discovery & Outreach Pitch Brief (`$0.02`)

```bash
curl -X POST "https://api.apify.com/v2/acts/raj_smb~smb-lead-audit-mcp/run-sync-get-dataset-items?token=${APIFY_API_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "pitch_brief",
    "industry": "dental",
    "business_name": "Bright Smile Dental",
    "urls": ["https://example.com"]
  }'
```

### Extract Public Contacts & Social Profiles (`$0.008` per site)

```bash
curl -X POST "https://api.apify.com/v2/acts/raj_smb~smb-lead-audit-mcp/run-sync-get-dataset-items?token=${APIFY_API_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "extract_contacts",
    "inspect_contact_page": true,
    "urls": ["https://example.com"]
  }'
```

---

## Self-Hosting on Railway (Standalone MCP + Bearer-Protected REST API)

This repository includes a production `Dockerfile` and `railway.json` with `/health` configured out of the box.

1. Deploy this repository to Railway (automatically uses `Dockerfile` and `railway.json`).
2. Configure environment variables:
   - `SMB_AUDIT_SERVER_MODE=true` (also auto-enabled whenever `PORT` is set outside Apify)
   - `SMB_AUDIT_API_KEY="your-secret-bearer-token"` (optional; when set, guards `/api/v1/*` JSON REST routes with `Authorization: Bearer <key>`)
3. Exposed endpoints:
   - `GET /health` — Healthcheck (`200 {"status": "ok", ...}`)
   - `GET /` — Server metadata, MCP endpoint discovery, tools, and pricing
   - `POST /mcp` — Stateless Streamable HTTP MCP server for Claude, Cursor, and n8n
   - `POST /api/v1/audit` — Single SMB website gap audit
   - `POST /api/v1/batch-audit` — Concurrent batch audit (1–50 URLs)
   - `POST /api/v1/contacts` — Public business contact extraction
   - `POST /api/v1/pitch-brief` — Deterministic agency outreach pitch brief

---

## Local Development & Testing

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Run the test suite
pytest -v

# Start standalone MCP + REST server on http://localhost:3000
SMB_AUDIT_SERVER_MODE=true python -m src.main
```
