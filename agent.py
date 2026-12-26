#!/usr/bin/env python3
"""Cost Ops Level 0 Agent.

A dependency-free prototype for Fly.io Hack-mas.

The user enters only a business name; website and notes are optional.
The agent researches independently: it fetches a supplied or discovered
website, asks Gemini through the Sprites connector with Google Search
grounding when supported (otherwise Gemini knowledge, labelled
unverified), infers the workflow, estimates volume, minutes, wage and
failure drivers as low/base/high ranges with rationale, and runs
deterministic maths on every scenario with a 50% haircut. Manual cost
inputs are optional overrides only.

Safety defaults:
- No message is sent.
- No money is spent.
- A supplied/discovered website is fetched read-only by default, then
  classified before costing.
- No cost model is produced for a non-operational site (for example a
  personal portfolio), an unidentified business, or insufficient evidence.
  Estimates are never presented as company data.
- Narrative is opt-in (--narrative; --gemini kept as an alias) and only
  enriches narrative text. All money maths stays deterministic and
  auditable in this file. The narrative must cite sourced evidence and
  must refuse to invent costs when cost_model is null; output that breaks
  that rule is rejected and replaced with a deterministic cited summary.
- Preferred model route: a DeepSeek (or any OpenAI-compatible Custom API)
  Sprites connector. The credential lives in the connector, outside the
  Sprite; this code only discovers the gateway base URL, either from
  COST_OPS_CONNECTOR_GATEWAY_BASE_URL or by running the documented
  `sprite-env connectors find <query> --json` inside the Sprite, and calls
  it with no Authorization header. No DeepSeek key is asked for, read, or
  stored by this code.
- Gemini via Sprites connector gateway SPRITES_GEMINI_GATEWAY (default http://sprite.internal/v1/gateway/gemini/Am57Fr8X0f48ZWLPYBy6Dg); direct Gemini via GEMINI_API_KEY fallback in the environment. Never hard-code
  any key here.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse


# ---------------------------------------------------------------------------
# Inputs and cost model
# ---------------------------------------------------------------------------

@dataclass
class Inputs:
    brand: str
    website: str = ""
    notes: str = ""
    unit: str = "order"                 # order, applicant, booking, ticket...
    volume_per_day: float = 350.0
    operating_days_per_month: float = 26.0
    manual_minutes_per_unit: float = 8.0
    target_minutes_per_unit: float = 4.0
    wage_per_hour: float = 2500.0       # currency units; sample uses naira
    currency: str = "NGN"
    failure_rate: float = 0.08          # share of units needing exception work
    cost_per_failure: float = 1500.0
    failure_reduction: float = 0.50     # optimized workflow cuts failures by this share
    haircut: float = 0.50               # conservative discount on claimed saving
    pilot_cost: float = 350000.0
    # Names actually supplied by the caller (web/API/JSON). Defaults above
    # exist only for the labelled fictional CLI sample / unit maths; the
    # web/API gate refuses to cost from them.
    supplied_fields: tuple[str, ...] = ()

    def validate(self) -> None:
        if not self.brand.strip():
            raise ValueError("brand is required")
        positives = {
            "volume_per_day": self.volume_per_day,
            "operating_days_per_month": self.operating_days_per_month,
            "manual_minutes_per_unit": self.manual_minutes_per_unit,
            "wage_per_hour": self.wage_per_hour,
        }
        for name, value in positives.items():
            if value <= 0:
                raise ValueError(f"{name} must be greater than 0")
        if self.target_minutes_per_unit < 0:
            raise ValueError("target_minutes_per_unit cannot be negative")
        if self.target_minutes_per_unit > self.manual_minutes_per_unit:
            raise ValueError(
                "Target minutes cannot be higher than current manual "
                "minutes. Lower the target or raise manual minutes, "
                "then try again.")
        for name in ("failure_rate", "failure_reduction", "haircut"):
            value = getattr(self, name)
            if not 0 <= value <= 1:
                raise ValueError(f"{name} must be between 0 and 1")
        if self.cost_per_failure < 0 or self.pilot_cost < 0:
            raise ValueError("costs cannot be negative")


@dataclass
class CostModel:
    current_handling_per_unit: float
    current_failure_per_unit: float
    current_total_per_unit: float
    optimized_handling_per_unit: float
    optimized_failure_per_unit: float
    optimized_total_per_unit: float
    gross_saving_per_unit: float
    conservative_saving_per_unit: float
    units_per_month: float
    current_monthly_cost: float
    optimized_monthly_cost: float
    gross_monthly_saving: float
    conservative_monthly_saving: float
    pilot_break_even_units: float | None
    pilot_break_even_days: float | None
    sensitivity: dict[str, dict[str, float]] = field(default_factory=dict)


def build_cost_model(inp: Inputs) -> CostModel:
    """Deterministic model. Every figure can be checked by hand.

    current handling  = manual minutes / 60 * wage per hour
    current failure   = failure rate * cost per failure
    optimized handling = target minutes / 60 * wage per hour
    optimized failure  = failure rate * (1 - failure reduction) * cost/failure
    conservative saving = gross saving * (1 - haircut)
    """
    inp.validate()
    cur_hand = inp.manual_minutes_per_unit / 60 * inp.wage_per_hour
    cur_fail = inp.failure_rate * inp.cost_per_failure
    opt_hand = inp.target_minutes_per_unit / 60 * inp.wage_per_hour
    opt_fail = inp.failure_rate * (1 - inp.failure_reduction) * inp.cost_per_failure
    cur_total = cur_hand + cur_fail
    opt_total = opt_hand + opt_fail
    gross_unit = cur_total - opt_total
    conservative_unit = gross_unit * (1 - inp.haircut)
    units_month = inp.volume_per_day * inp.operating_days_per_month

    break_units = None
    break_days = None
    if conservative_unit > 0 and inp.pilot_cost > 0:
        break_units = inp.pilot_cost / conservative_unit
        break_days = break_units / inp.volume_per_day

    sensitivity: dict[str, dict[str, float]] = {}
    for label, volume_factor, saving_factor in (
        ("low", 0.5, 0.5),
        ("base", 1.0, 1.0),
        ("high", 1.5, 1.5),
    ):
        sensitivity[label] = {
            "units_per_month": units_month * volume_factor,
            "conservative_saving_per_unit": conservative_unit * saving_factor,
            "conservative_monthly_saving": units_month * volume_factor
            * conservative_unit * saving_factor,
        }

    return CostModel(
        current_handling_per_unit=cur_hand,
        current_failure_per_unit=cur_fail,
        current_total_per_unit=cur_total,
        optimized_handling_per_unit=opt_hand,
        optimized_failure_per_unit=opt_fail,
        optimized_total_per_unit=opt_total,
        gross_saving_per_unit=gross_unit,
        conservative_saving_per_unit=conservative_unit,
        units_per_month=units_month,
        current_monthly_cost=cur_total * units_month,
        optimized_monthly_cost=opt_total * units_month,
        gross_monthly_saving=gross_unit * units_month,
        conservative_monthly_saving=conservative_unit * units_month,
        pilot_break_even_units=break_units,
        pilot_break_even_days=break_days,
        sensitivity=sensitivity,
    )


# ---------------------------------------------------------------------------
# Outside-in workflow mapping (Level 0)
# ---------------------------------------------------------------------------

WORKFLOW_TEMPLATES: dict[str, dict[str, Any]] = {
    "logistics": {
        "keywords": ("logistic", "delivery", "dispatch", "rider", "courier",
                     "shipment", "parcel", "fulfil", "warehouse"),
        "stages": ["Request received", "Price and availability checked",
                   "Rider or driver assigned", "Pickup confirmed",
                   "In transit updates", "Delivery confirmed",
                   "Exception handled (no rider, delay, failed delivery)",
                   "Payment reconciled"],
        "leaks": ["No-rider and late-assignment exceptions handled by phone/chat",
                  "Status scattered across chat, calls and spreadsheets",
                  "Customers chase updates, creating repeat support work",
                  "Failed deliveries discovered late, after cost is sunk"],
        "optimized": ["One intake queue with required fields and zone",
                      "Assignment exception desk: auto-flag unassigned after a time limit",
                      "Rescue callback list ranked by age and value",
                      "Customer status updates from one source of truth",
                      "Daily exception report: cause, cost, owner"],
    },
    "recruitment": {
        "keywords": ("recruit", "hiring", "applicant", "candidate", "jobs",
                     "hr ", "payroll", "outsourcing"),
        "stages": ["Application received", "Screened against role criteria",
                   "Shortlisted", "Interview scheduled", "Client update sent",
                   "Offer and onboarding", "Status reconciled across channels"],
        "leaks": ["Applications split across portal, forms, email and job boards",
                  "Duplicate applicants screened twice",
                  "Stale roles keep collecting applications",
                  "No single status, so staff re-check by hand"],
        "optimized": ["One intake queue for every channel",
                      "Duplicate detection before screening",
                      "Deterministic fit score with reasons shown",
                      "Stale-role expiry and applicant status updates",
                      "Client proposal queue beside the applicant queue"],
    },
    "salon": {
        # Salon needs salon evidence itself. Bare beauty/hair/booking/
        # appointment appear all over media and retail pages and must
        # never classify a publisher as a salon.
        "keywords": ("salon", "barber", "barbershop", "beauty salon",
                     "hair salon", "nail salon", "spa"),
        "stages": ["Enquiry received", "Service and price confirmed",
                   "Slot booked", "Reminder sent", "Service delivered",
                   "Payment taken", "Follow-up and rebooking"],
        "leaks": ["Price questions answered one by one in chat",
                  "No-shows with no reminder or deposit rule",
                  "Regulars not prompted to rebook",
                  "Owner is the booking system"],
        "optimized": ["Booking page with live price list and QR code",
                      "Reminder before appointment, owner-approved",
                      "Rebooking prompt timed to service cycle",
                      "Owner dashboard for prices, products and bookings"],
    },
    "ecommerce": {
        "keywords": ("shop", "store", "ecommerce", "e-commerce", "checkout",
                     "cart", "marketplace", "orders"),
        "stages": ["Order placed", "Payment confirmed", "Stock checked",
                   "Packed", "Dispatched", "Delivered or returned",
                   "Support and refunds"],
        "leaks": ["Stock mismatches found after payment",
                  "Manual order confirmation in chat",
                  "Returns and refunds tracked by memory",
                  "Repeat where-is-my-order support"],
        "optimized": ["Stock check before payment capture",
                      "Automatic order status updates",
                      "Returns queue with reason codes",
                      "Daily unfulfilled-order exception list"],
    },
    "food": {
        "keywords": ("food", "restaurant", "kitchen", "meal", "grocery",
                     "groceries", "menu"),
        "stages": ["Order received", "Kitchen accepts", "Prepared",
                   "Rider assigned", "Delivered", "Complaint or refund handled"],
        "leaks": ["Rider assignment delays while food waits",
                  "Menu or stock mismatch causing cancellations",
                  "Refund decisions with no record"],
        "optimized": ["Assignment timer with exception escalation",
                      "Live menu availability",
                      "Refund reason codes and daily cost report"],
    },
    "media": {
        "keywords": ("digital media", "media company", "media platform",
                     "newsroom", "editorial", "publisher", "publishing",
                     "advertising", "ad campaign", "advertiser"),
        "stages": ["Story or campaign brief received",
                   "Editorial or ad-ops assignment",
                   "Draft, assets and approvals checked",
                   "Published or campaign launched",
                   "Audience and advertiser reporting",
                   "Correction, takedown or make-good handled"],
        "leaks": ["Editorial and ad-ops handoffs scattered across chat and email",
                  "Approvals and asset checks repeated by hand",
                  "Corrections and advertiser make-goods found late",
                  "Campaign reporting rebuilt manually each cycle"],
        "optimized": ["One editorial/ad-ops intake queue with owner and deadline",
                      "Approval checklist for assets, rights and brand safety",
                      "Correction and make-good exception desk",
                      "Advertiser reporting from one source of truth"],
    },
    "fintech": {
        "keywords": ("fintech", "payments", "payment platform", "banking",
                     "wallet", "lending", "transactions"),
        "stages": ["Transaction or application received", "KYC and risk checks",
                   "Processed or approved", "Customer notified",
                   "Dispute, reversal or failed transaction handled"],
        "leaks": ["Failed transactions and disputes handled by hand",
                  "KYC exceptions scattered across channels",
                  "Reconciliation breaks found late"],
        "optimized": ["One transaction exception queue ranked by value and age",
                      "KYC checklist with duplicate detection",
                      "Daily reconciliation break report with owner"]},
    "health": {
        "keywords": ("hospital", "clinic", "healthcare", "medical centre",
                     "medical center", "diagnostics", "pharmacy"),
        "stages": ["Patient request received", "Triage and slot confirmed",
                   "Visit or test completed", "Results delivered",
                   "Follow-up, billing or complaint handled"],
        "leaks": ["Appointment and results chasing by phone/chat",
                  "No-shows and late results with no exception list",
                  "Billing queries reconciled by hand"],
        "optimized": ["One patient intake queue with triage fields",
                      "Results and no-show exception desk",
                      "Reminder and follow-up prompts, staff approved"]},
    "education": {
        "keywords": ("school", "academy", "university", "training centre",
                     "training center", "e-learning", "online courses",
                     "students"),
        "stages": ["Enquiry or application received", "Eligibility checked",
                   "Enrolled and onboarded", "Learning support delivered",
                   "Completion, billing or complaint handled"],
        "leaks": ["Admissions enquiries split across channels",
                  "Incomplete applications chased by hand",
                  "Student support status in chat and memory"],
        "optimized": ["One admissions intake queue with required fields",
                      "Incomplete-application exception list",
                      "Student status updates from one source of truth"]},
}

GENERIC = {
    "stages": ["Request received", "Checked and qualified", "Work assigned",
               "Work done", "Customer updated", "Exception handled",
               "Record closed and reconciled"],
    "leaks": ["Work arrives through several channels with no single queue",
              "Status lives in chat and memory",
              "Exceptions found late, by the customer",
              "Repeat questions answered by hand"],
    "optimized": ["One intake queue with required fields",
                  "Exception list ranked by age and value",
                  "Status updates from one source of truth",
                  "Daily report: volume, exceptions, cost, owner"],
}

SIGNAL_PATTERNS: dict[str, str] = {
    "google forms": "Intake leaves the website for a Google Form",
    "forms.gle": "Intake leaves the website for a Google Form",
    "whatsapp": "WhatsApp is a visible intake or support channel",
    "wa.me": "WhatsApp is a visible intake or support channel",
    "instagram": "Instagram is a visible sales or support channel",
    "spreadsheet": "Spreadsheet mentioned in notes: likely manual tracking",
    "excel": "Spreadsheet mentioned in notes: likely manual tracking",
    "manual": "Manual process mentioned in notes",
    "phone": "Phone handling mentioned",
    "no rider": "No-rider exceptions observed",
    "delay": "Delays observed in outside data",
    "complaint": "Customer complaints observed in outside data",
    "review": "Public reviews available as evidence",
}


def _keyword_hits(text: str, keywords: tuple[str, ...]) -> list[str]:
    lowered = f" {text.lower()} "
    return [kw.strip() for kw in keywords if kw in lowered]


def detect_workflow(text: str) -> tuple[str, dict[str, Any]]:
    lowered = f" {text.lower()} "
    best_name, best_score = "generic operations", 0
    for name, template in WORKFLOW_TEMPLATES.items():
        score = sum(1 for kw in template["keywords"] if kw in lowered)
        if score > best_score:
            best_name, best_score = name, score
    if best_score == 0:
        return best_name, GENERIC
    return best_name, WORKFLOW_TEMPLATES[best_name]


def detect_signals(text: str) -> list[str]:
    lowered = text.lower()
    return [label for needle, label in SIGNAL_PATTERNS.items() if needle in lowered]


# Site classification gate. A cost model needs an operational business with
# repeatable units (orders, bookings, applicants...). A personal portfolio,
# blog, or a page we could not read is not that, and inventing volume/minutes
# for it is exactly the hallucination this gate exists to prevent.
PORTFOLIO_KEYWORDS = ("portfolio", "about me", "my projects", "my work",
                      "resume", "résumé", "curriculum vitae", "hire me",
                      "my skills", "selected work", "personal website",
                      "i am a ", "i'm a ")
PERSONAL_KEYWORDS = ("about me", "my projects", "my work", "resume",
                     "hire me", "my skills", "selected work", "i am a ",
                     "i'm a ", "my experience", "get in touch with me")
CONTENT_KEYWORDS = ("blog", "newsletter", "latest posts", "articles",
                    "subscribe", "podcast episodes")
TRANSACTION_KEYWORDS = ("book now", "order now", "checkout", "add to cart",
                        "request a quote", "get a quote", "our services",
                        "price list", "pricing", "customers", "clients",
                        "delivery area", "opening hours", "book a ",
                        "place an order", "apply now")


def classify_site(text: str, brand: str = "", website: str = "") -> dict[str, Any]:
    """Classify fetched/observed text before any costing.

    Returns site_type, operational (bool), evidence (matched phrases) and
    workflow scores. Conservative: one stray keyword is not evidence.
    """
    combined = " ".join([brand, website, text])
    workflow_scores = {
        name: _keyword_hits(combined, template["keywords"])
        for name, template in WORKFLOW_TEMPLATES.items()
    }
    best_workflow = max(workflow_scores, key=lambda n: len(workflow_scores[n]))
    best_hits = workflow_scores[best_workflow]
    portfolio_hits = _keyword_hits(combined, PORTFOLIO_KEYWORDS)
    personal_hits = _keyword_hits(combined, PERSONAL_KEYWORDS)
    content_hits = _keyword_hits(combined, CONTENT_KEYWORDS)
    transaction_hits = _keyword_hits(combined, TRANSACTION_KEYWORDS)
    word_count = len(text.split())

    # Personal portfolio: the word portfolio plus first-person signals, or
    # several first-person signals alone. An agency "portfolio" page with
    # strong transactional/workflow evidence is not caught by this alone.
    is_portfolio = (
        ("portfolio" in portfolio_hits and len(personal_hits) >= 1)
        or len(personal_hits) >= 3
        # Brand/URL/notes explicitly say portfolio and nothing on the
        # page evidences transactions or an operation (agency guard).
        or ("portfolio" in portfolio_hits and not transaction_hits
            and len(best_hits) == 0)
        # Brand/URL explicitly say "portfolio" and the page shows no
        # strong operation (thin SPA text often scores 1 stray keyword).
        or ("portfolio" in f"{brand} {website}".lower()
            and len(best_hits) < 2 and len(transaction_hits) < 3)
    ) and len(best_hits) < 3
    if is_portfolio:
        return {"site_type": "personal portfolio", "operational": False,
                "evidence": sorted(set(portfolio_hits + personal_hits)),
                "workflow_scores": {k: len(v) for k, v in workflow_scores.items()},
                "word_count": word_count,
                "reason": "The site presents a person and their work, not a "
                          "repeatable business operation with units to cost."}
    if len(content_hits) >= 2 and len(best_hits) < 2 \
            and not transaction_hits and best_workflow != "media":
        return {"site_type": "content / blog", "operational": False,
                "evidence": content_hits,
                "workflow_scores": {k: len(v) for k, v in workflow_scores.items()},
                "word_count": word_count,
                "reason": "The site publishes content; no operational "
                          "workflow with repeatable units was evidenced."}
    if len(best_hits) >= 2 or (len(best_hits) >= 1 and transaction_hits) \
            or len(transaction_hits) >= 3:
        site_type = best_workflow if best_hits else "operational business"
        return {"site_type": site_type, "operational": True,
                "evidence": sorted(set(best_hits + transaction_hits)),
                "workflow_scores": {k: len(v) for k, v in workflow_scores.items()},
                "word_count": word_count,
                "reason": "Operational workflow evidence found on the site "
                          "or in the supplied notes."}
    return {"site_type": "unknown / insufficient evidence", "operational": False,
            "evidence": sorted(set(best_hits + transaction_hits)),
            "workflow_scores": {k: len(v) for k, v in workflow_scores.items()},
            "word_count": word_count,
            "reason": "Not enough evidence of an operational business with "
                      "repeatable units to model honestly."}


def _assert_public_url(url: str) -> None:
    """Block SSRF: only http(s) to a public host may be fetched."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("website must be an http(s) URL")
    host = parsed.hostname
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"website host does not resolve: {host}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError("website resolves to a non-public address; refusing to fetch")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        _assert_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _html_to_text(raw_html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw_html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def fetch_page(url: str, timeout: float = 10.0,
               max_bytes: int = 300_000) -> dict[str, Any]:
    """One public page: text, title, headings, meta description, links."""
    _assert_public_url(url)
    request = urllib.request.Request(
        url, headers={"User-Agent": "CostOpsLevel0Agent/0.3 (read-only teardown)"}
    )
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    with opener.open(request, timeout=timeout) as response:  # noqa: S310
        final_url = response.geturl()
        raw = response.read(max_bytes).decode("utf-8", errors="ignore")
    def _grab(pattern: str) -> list[str]:
        return [_html_to_text(m) for m in
                re.findall(pattern, raw, flags=re.I | re.S) if _html_to_text(m)]
    titles = _grab(r"<title[^>]*>(.*?)</title>")
    headings = _grab(r"<h[1-3][^>]*>(.*?)</h[1-3]>")[:20]
    meta = re.findall(
        r"<meta[^>]+(?:name|property)=[\"\'](?:description|og:description)[\"\']"
        r"[^>]+content=[\"\']([^\"\']+)[\"\']", raw, flags=re.I)
    links: list[dict[str, str]] = []
    for href, label in re.findall(
            r"<a[^>]+href=[\"\']([^\"\']+)[\"\'][^>]*>(.*?)</a>", raw,
            flags=re.I | re.S):
        links.append({"url": urljoin(final_url, html.unescape(href)),
                      "label": _html_to_text(label)[:80]})
    return {"url": final_url, "title": titles[0] if titles else "",
            "headings": headings,
            "meta_description": html.unescape(meta[0]).strip() if meta else "",
            "text": _html_to_text(raw), "links": links}


def fetch_website_text(url: str, timeout: float = 10.0,
                       max_bytes: int = 300_000) -> str:
    """Read-only fetch of a public page (default when a URL is supplied)."""
    return fetch_page(url, timeout, max_bytes)["text"]


# Public pages worth reading for a Level 0 teardown, in priority order.
_PAGE_HINTS = ("about", "service", "pricing", "price", "contact", "faq",
               "help", "how-it-works", "how", "booking", "book", "order",
               "menu", "jobs", "careers", "team", "docs", "support")
_PAGE_EXCLUDE = ("login", "sign-in", "signin", "sign-up", "signup",
                 "register", "cart", "checkout", "admin", "account",
                 "privacy", "terms", "cookie")


def fetch_website_bundle(url: str, max_pages: int = 6,
                         page_fetcher=fetch_page) -> dict[str, Any]:
    """Homepage plus up to max_pages-1 same-host public detail pages.

    Read-only, same host only, no login/checkout/admin paths. A failed
    sub-page is recorded, not fatal; a failed homepage raises.
    """
    home = page_fetcher(url)
    host = urlparse(home["url"]).hostname
    candidates: list[tuple[int, str]] = []
    seen = {home["url"].rstrip("/")}
    for link in home.get("links", []):
        target = link["url"].split("#")[0]
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or parsed.hostname != host:
            continue
        path = (parsed.path or "/").lower()
        if target.rstrip("/") in seen or any(x in path for x in _PAGE_EXCLUDE):
            continue
        if path.endswith((".pdf", ".jpg", ".png", ".zip", ".mp4")):
            continue
        score = next((i for i, h in enumerate(_PAGE_HINTS)
                      if h in path or h in link.get("label", "").lower()), None)
        if score is None:
            continue
        seen.add(target.rstrip("/"))
        candidates.append((score, target))
    pages = [home]
    errors: list[dict[str, str]] = []
    for _, target in sorted(candidates)[:max_pages - 1]:
        try:
            pages.append(page_fetcher(target))
        except Exception as exc:  # recorded as a gap, never invented over
            errors.append({"url": target,
                           "error": str(exc) or exc.__class__.__name__})
    return {"pages": pages, "errors": errors,
            "text": "\n".join(pg["text"] for pg in pages)}


_EVIDENCE_KEYWORDS = (
    "whatsapp", "google form", "forms.gle", "spreadsheet", "excel",
    "phone", "call us", "book", "booking", "appointment", "order",
    "delivery", "dispatch", "rider", "delay", "no rider", "price",
    "pricing", "₦", "ngn", "opening hours", "review", "complaint",
    "apply", "applicant", "checkout", "cart", "menu", "refund",
    "portfolio", "about me", "my projects", "resume", "hire me",
)


def extract_evidence(pages: list[dict[str, Any]], notes: str = "",
                     limit: int = 24) -> list[dict[str, str]]:
    """Sourced evidence snippets. Every item names where it was seen."""
    evidence: list[dict[str, str]] = []
    seen: set[str] = set()
    sources = [(pg["url"], " ".join([pg.get("title", ""),
                                     pg.get("meta_description", ""),
                                     " ".join(pg.get("headings", [])),
                                     pg.get("text", "")]))
               for pg in pages]
    if notes.strip():
        sources.append(("supplied notes", notes))
    for source, text in sources:
        for sentence in re.split(r"(?<=[.!?])\s+|\s{2,}", text):
            snippet = sentence.strip()[:240]
            lowered = snippet.lower()
            if len(snippet) < 12 or snippet in seen:
                continue
            hits = [kw for kw in _EVIDENCE_KEYWORDS if kw in lowered]
            if not hits:
                continue
            seen.add(snippet)
            evidence.append({"source": source, "snippet": snippet,
                             "signals": ", ".join(hits[:4])})
            if len(evidence) >= limit:
                return evidence
    return evidence


def extract_competitors(text: str) -> list[dict[str, str]]:
    """Explicitly evidenced competitors from public/supplied text only.

    Recognises supplied phrasing like "competitor: X", "competitors: X, Y"
    or "versus X" in notes/site text. Otherwise returns [] and the report
    says no competitor was evidenced.
    """
    found: list[dict[str, str]] = []
    for match in re.finditer(
            r"competitors?\s*[:\-]\s*([^.;\n]+)", text, flags=re.I):
        for name in re.split(r",|\band\b", match.group(1)):
            name = name.strip(" .")
            if 1 < len(name) <= 60:
                found.append({"name": name,
                              "basis": "explicitly named as a competitor "
                                       "in supplied/public text"})
    return found[:8]


_WORKFLOW_ALIASES = {
    "digital media": "media", "media/content": "media",
    "content/media": "media", "publishing": "media",
    "news media": "media", "news": "media", "advertising": "media",
    "food delivery": "food", "restaurant": "food",
    "e-commerce": "ecommerce", "e commerce": "ecommerce",
    "generic": "generic operations", "operations": "generic operations",
    "financial services": "fintech", "payments": "fintech",
    "healthcare": "health", "medical": "health",
    "edtech": "education", "training": "education",
}


def _normalize_workflow(value: Any) -> str:
    name = re.sub(r"\s+", " ", str(value or "").strip().lower())
    return _WORKFLOW_ALIASES.get(name, name)


def _clean_unit(value: Any) -> str:
    unit = re.sub(r"[^a-z0-9 /-]", "", str(value or "").strip().lower())
    unit = re.sub(r"\s+", " ", unit).strip(" /-")
    return unit[:40] if unit and len(unit.split()) <= 3 else ""



# ---------------------------------------------------------------------------
# Outside-in triangulation signals (1 scale, 2 pricing, 3 headcount,
# 4 process observation, 6 competitor compare, plus review mining).
# Deterministic extractors read fetched public text; Gemini research may
# add structured signals. Every signal carries a source label: fetched
# public page, grounded research, or model knowledge UNVERIFIED. Signals
# inform estimate rationale and sanity checks; they never become
# company data and never alter the deterministic maths directly.
# ---------------------------------------------------------------------------

_MONEY_RE = re.compile(
    r"(?:₦|NGN|N(?=\d)|\$)\s?(\d[\d,]*(?:\.\d+)?)\s*(k|m|million|billion)?",
    re.I)
_CHANNEL_PATTERNS = {
    "WhatsApp": r"whatsapp", "email": r"\bemail\b|@[\w.]+\.[a-z]{2,}",
    "phone": r"call us|phone|hotline|\+234|\b0[789]\d{9}\b",
    "live chat": r"live chat|chat with us|chat support",
    "help centre/FAQ": r"help cent(?:re|er)|\bfaq\b|support cent",
    "web form": r"google form|forms\.gle|contact form|request form",
    "in-app support": r"in[- ]app (?:support|chat|help)",
    "social DM": r"instagram|twitter|facebook messenger|\bdm us\b",
}
_STEP_PATTERNS = {
    "sign up / register": r"sign up|register|create (?:an )?account",
    "browse / search": r"browse|search (?:for|products|vendors)",
    "order / book / apply": r"order now|place (?:an )?order|book now|apply now|request a quote",
    "pay / checkout": r"checkout|pay (?:online|now|with)|add to cart",
    "confirm": r"confirmation|confirm(?:ed)? (?:your|the) (?:order|booking)",
    "track": r"track (?:your|the)|order tracking|live tracking",
    "delivery / fulfilment": r"delivery|dispatch|rider|fulfil",
    "refund / returns": r"refund|return policy|money[- ]back",
    "support / complaint": r"complaint|support ticket|contact support",
}
_COMPLAINT_PATTERNS = {
    "delay": r"\bdelay(?:ed|s)?\b|late delivery|took (?:too )?long",
    "refund": r"refund (?:not|never|delay|issue|problem)|no refund",
    "no rider/driver": r"no rider|no driver|rider (?:cancel|never)",
    "cancellation": r"cancel(?:led|lation) (?:my|the|order)",
    "wrong/missing item": r"wrong (?:item|order)|missing item|incomplete order",
    "poor support": r"no response|unresponsive|poor (?:customer )?support|ignored",
    "failed transaction": r"failed transaction|debited|charged twice",
}


def _money_amounts(text: str) -> list[float]:
    out = []
    for num, suffix in _MONEY_RE.findall(text or ""):
        try:
            value = float(num.replace(",", ""))
        except ValueError:
            continue
        mult = {"k": 1_000, "m": 1_000_000, "million": 1_000_000,
                "billion": 1_000_000_000}.get((suffix or "").lower(), 1)
        value *= mult
        if 10 <= value <= 100_000_000:
            out.append(value)
    return sorted(out)


def _snippet_for(pattern: str, text: str) -> str:
    m = re.search(pattern, text or "", flags=re.I)
    if not m:
        return ""
    start = max(0, m.start() - 60)
    return re.sub(r"\s+", " ", text[start:m.end() + 120]).strip()[:220]


def process_observation(text: str) -> dict[str, Any]:
    """4: support channels, visible steps, refund policy from public text."""
    lowered = (text or "").lower()
    channels = [name for name, pat in _CHANNEL_PATTERNS.items()
                if re.search(pat, lowered)]
    steps = [name for name, pat in _STEP_PATTERNS.items()
             if re.search(pat, lowered)]
    return {
        "support_channels": channels,
        "channel_count": len(channels),
        "visible_steps": steps,
        "visible_step_count": len(steps),
        "refund_policy": _snippet_for(
            r"refund|return policy|money[- ]back", text),
        "response_time_signal": _snippet_for(
            r"respond(?:s|ed)? within|response time|reply within|"
            r"support hours|opening hours", text),
        "manual_channel_risk": (
            "WhatsApp/phone/form channels imply manual handling per unit"
            if {"WhatsApp", "phone", "web form"} & set(channels) else
            "No manual channel evidenced in fetched text"),
    }


def pricing_signals(text: str) -> dict[str, Any]:
    """2: visible prices/fees and any stated commission/take rate."""
    amounts = _money_amounts(text)
    take = re.search(
        r"(\d+(?:\.\d+)?)\s*%\s*(?:commission|take rate|service fee|"
        r"platform fee)", (text or "").lower())
    fee = re.search(
        r"delivery fee[^.]{0,60}?(?:₦|NGN|\$)\s?(\d[\d,]*)",
        text or "", flags=re.I)
    result: dict[str, Any] = {
        "visible_price_count": len(amounts),
        "visible_price_range": ([amounts[0], amounts[len(amounts) // 2],
                                 amounts[-1]] if amounts else []),
        "take_rate_percent": float(take.group(1)) if take else None,
        "delivery_fee": (float(fee.group(1).replace(",", ""))
                         if fee else None),
        "note": "Visible prices are basket/menu signals, not company "
                "revenue per unit, unless a fee/take rate is stated.",
    }
    return result


def headcount_signals(text: str) -> dict[str, Any]:
    """3: employees, open roles and salary clues in public text."""
    lowered = (text or "").lower()
    emp = re.search(r"(\d[\d,]*)\+?\s*(?:employees|staff|team members)",
                    lowered)
    roles = re.findall(
        r"(customer (?:support|success|experience)|operations|dispatch|"
        r"rider|sales|marketing|engineering|product|finance|hr|"
        r"recruit(?:er|ment))[^.\n]{0,40}?(?:officer|associate|"
        r"executive|manager|lead|specialist|representative|agent)",
        lowered)
    salary = _snippet_for(r"salary|₦\s?\d[\d,]*\s*(?:per month|/month|monthly)",
                          text)
    return {
        "employees": float(emp.group(1).replace(",", "")) if emp else None,
        "hiring_signal": bool(re.search(
            r"we(?:'re| are) hiring|open (?:roles|positions)|join (?:our|the) team|"
            r"careers|vacanc", lowered)),
        "open_role_mentions": sorted(set(roles))[:10],
        "support_ops_hiring": any(
            any(k in r for k in ("support", "operations", "dispatch"))
            for r in roles),
        "salary_signal": salary,
    }


def review_signals(text: str) -> dict[str, Any]:
    """Review mining: rating/count and complaint themes = failure signal."""
    lowered = (text or "").lower()
    rating = re.search(r"(\d(?:\.\d)?)\s*(?:/|out of)\s*5", lowered)
    count = re.search(r"(\d[\d,]*)\s*(?:reviews|ratings)", lowered)
    downloads = re.search(
        r"(\d[\d,]*(?:\.\d+)?)\s*([km])?\+?\s*(?:downloads|installs)",
        lowered)
    themes = {name: len(re.findall(pat, lowered))
              for name, pat in _COMPLAINT_PATTERNS.items()}
    themes = {k: v for k, v in themes.items() if v}
    return {
        "rating_out_of_5": float(rating.group(1)) if rating else None,
        "review_count": (float(count.group(1).replace(",", ""))
                         if count else None),
        "app_downloads_text": downloads.group(0) if downloads else "",
        "complaint_themes": themes,
        "failure_signal": (
            "Complaint themes in public text: " + ", ".join(
                f"{k} x{v}" for k, v in sorted(
                    themes.items(), key=lambda kv: -kv[1]))
            if themes else
            "No complaint themes found in fetched text; failure rate "
            "rests on research/benchmark only"),
    }


def _label_for_mode(mode: str) -> str:
    return ("grounded research" if mode == "grounded" else
            "model knowledge, UNVERIFIED" if mode == "knowledge_unverified"
            else "no research")


def _as_signal_list(raw: Any) -> list[dict[str, str]]:
    out = []
    for item in raw or []:
        if isinstance(item, dict):
            text = str(item.get("signal") or item.get("text") or
                       item.get("name") or "").strip()
            if item.get("value") not in (None, ""):
                text = f"{text}: {item['value']}".strip(": ")
            source = str(item.get("source") or "").strip()
        else:
            text, source = str(item).strip(), ""
        if text:
            out.append({"signal": text[:240], "source": source[:240]})
    return out[:12]


def outside_in_signals(text: str, research: dict[str, Any] | None,
                       fetched: bool) -> dict[str, Any]:
    """Merge deterministic fetched signals with structured research."""
    research = research or {}
    mode = str(research.get("mode") or "none")
    label = _label_for_mode(mode)
    fetched_label = ("fetched public pages" if fetched else
                     "supplied notes / research text only")
    scale = _scale_signals(" ".join(
        [text, str(research.get("summary", ""))]))
    pricing_r = research.get("pricing") if isinstance(
        research.get("pricing"), dict) else {}
    head_r = research.get("headcount_signals") if isinstance(
        research.get("headcount_signals"), dict) else {}
    process_r = research.get("process_observation") if isinstance(
        research.get("process_observation"), dict) else {}
    review_r = research.get("review_signals") if isinstance(
        research.get("review_signals"), dict) else {}
    process_f = process_observation(text)
    return {
        "scale": {
            "label": fetched_label + " + " + label,
            "signals": _as_signal_list(research.get("scale_signals")),
            "detected": scale,
            "note": "Scale proxies size the volume range; they are not "
                    "reported volume.",
        },
        "pricing": {
            "label": label,
            "fetched": pricing_signals(text),
            "research": pricing_r,
            "note": "Revenue per unit must cap believable cost per unit; "
                    "see revenue_sanity.",
        },
        "headcount": {
            "label": fetched_label + " + " + label,
            "fetched": headcount_signals(text),
            "research": head_r,
            "note": "Open support/ops roles signal both scale and "
                    "manual-handling pain; salary clues size wage.",
        },
        "process": {
            "label": fetched_label + " + " + label,
            "fetched": process_f,
            "research": process_r,
            "note": "Visible steps/channels size manual minutes; a "
                    "refund policy sizes failure handling.",
        },
        "reviews": {
            "label": fetched_label + " + " + label,
            "fetched": review_signals(text),
            "research": review_r,
            "note": "Complaint themes are a failure-rate signal, not a "
                    "measured failure rate.",
        },
    }


def revenue_sanity(signals: dict[str, Any], model: dict[str, Any],
                   unit: str, currency: str) -> dict[str, Any]:
    """2: deterministic cap check. Warns, never rewrites the maths."""
    pricing = (signals.get("pricing") or {}).get("research") or {}
    rng = _valid_range(pricing.get("revenue_per_unit_range"),
                       "cost_per_failure")
    take = pricing.get("take_rate_percent_range") or pricing.get(
        "take_rate_percent")
    basket = _valid_range(pricing.get("basket_range"), "cost_per_failure")
    basis = str(pricing.get("basis") or "")
    if rng is None and basket and take:
        try:
            if isinstance(take, (list, tuple)):
                t_low, t_base, t_high = (float(take[0]), float(take[1]),
                                         float(take[2]))
            else:
                t_low = t_base = t_high = float(take)
            rng = (basket[0] * t_low / 100, basket[1] * t_base / 100,
                   basket[2] * t_high / 100)
            basis = (basis + " Revenue derived deterministically as "
                     "basket x take rate.").strip()
        except (TypeError, ValueError, IndexError):
            rng = None
    if not rng or rng[1] <= 0:
        return {"status": "unknown", "revenue_per_unit_range": [],
                "cost_to_revenue_ratio_base": None,
                "warning": "No revenue-per-unit or basket x take-rate "
                           "signal was evidenced, so no revenue cap "
                           "check was possible. Verify pricing before "
                           "quoting cost per " + unit + ".",
                "basis": basis, "label": (signals.get("pricing") or {}).get(
                    "label", "")}
    cost_base = float(model["current_total_per_unit"])
    ratio = cost_base / rng[1]
    if cost_base > rng[2]:
        status = "critical"
        warning = (f"Modelled current cost {money(cost_base, currency)} per "
                   f"{unit} exceeds even the high revenue estimate "
                   f"{money(rng[2], currency)} per {unit}. Either drivers "
                   "are overstated, revenue is understated, or the unit "
                   "is subsidised. Do not quote until reconciled.")
    elif cost_base > rng[1]:
        status = "warning"
        warning = (f"Modelled current cost {money(cost_base, currency)} per "
                   f"{unit} exceeds base revenue estimate "
                   f"{money(rng[1], currency)} per {unit} "
                   f"({ratio:.0%} of revenue). Possible subsidy or "
                   "overstated drivers; verify before quoting.")
    elif ratio > 0.6:
        status = "tight"
        warning = (f"Modelled handling+failure cost is {ratio:.0%} of "
                   f"base revenue per {unit}; plausible only if other "
                   "costs are small. Verify.")
    else:
        status = "ok"
        warning = (f"Modelled cost is {ratio:.0%} of base revenue per "
                   f"{unit}, inside the revenue cap.")
    return {"status": status,
            "revenue_per_unit_range": [rng[0], rng[1], rng[2]],
            "cost_to_revenue_ratio_base": round(ratio, 4),
            "warning": warning, "basis": basis,
            "label": (signals.get("pricing") or {}).get("label", "")}


def competitor_compare(target_text: str,
                       competitor: dict[str, Any] | None,
                       competitor_pages: list[dict[str, Any]] | None,
                       fetch_error: str = "") -> dict[str, Any]:
    """6: fetched competitor workflow vs target; research-only if no fetch."""
    if not competitor:
        return {"status": "none", "competitor": None,
                "note": "No competitor returned, so no workflow compare."}
    base = {"competitor": competitor.get("name"),
            "competitor_website": competitor.get("website", ""),
            "label": competitor.get("label", "")}
    if not competitor_pages:
        return {**base, "status": "research_only",
                "note": ("Competitor named by research but its site was "
                         "not fetched"
                         + (f" ({fetch_error})" if fetch_error else
                            " (no website URL from research)")
                         + "; compare is research context only, not "
                           "observed workflow.")}
    comp_text = "\n".join(pg.get("text", "") for pg in competitor_pages)
    target_p, comp_p = process_observation(target_text), \
        process_observation(comp_text)
    target_price, comp_price = pricing_signals(target_text), \
        pricing_signals(comp_text)
    diffs = []
    if comp_p["channel_count"] != target_p["channel_count"]:
        diffs.append(
            f"Support channels: target {target_p['channel_count']} "
            f"({', '.join(target_p['support_channels']) or 'none seen'}) vs "
            f"{competitor.get('name')} {comp_p['channel_count']} "
            f"({', '.join(comp_p['support_channels']) or 'none seen'}).")
    if comp_p["visible_step_count"] != target_p["visible_step_count"]:
        diffs.append(
            f"Visible workflow steps: target "
            f"{target_p['visible_step_count']} vs competitor "
            f"{comp_p['visible_step_count']} "
            f"({', '.join(comp_p['visible_steps'])}). More visible steps "
            "usually means more handling minutes, confirm live.")
    if bool(comp_p["refund_policy"]) != bool(target_p["refund_policy"]):
        diffs.append(
            "Refund policy visible on "
            + ("competitor site only." if comp_p["refund_policy"]
               else "target site only."))
    return {**base, "status": "fetched",
            "pages_checked": [pg["url"] for pg in competitor_pages],
            "target_process": target_p, "competitor_process": comp_p,
            "target_pricing": target_price,
            "competitor_pricing": comp_price,
            "differences": diffs or [
                "No channel/step/refund difference observed on fetched "
                "pages; do not claim a workflow gap from this alone."],
            "note": "Observed from fetched public pages only; steps are "
                    "visible surface, not internal process."}


# ---------------------------------------------------------------------------
# Independent estimation: ranges with rationale, never company data
# ---------------------------------------------------------------------------

# Workflow benchmark ranges used only when research/site evidence does not
# pin a driver down. They are deliberately wide: the range IS the honesty.
# volume/day, manual min, target min, wage/hr (NGN), failure rate,
# cost/failure (NGN). Each is (low, base, high).
ESTIMATE_BENCHMARKS: dict[str, dict[str, tuple[float, float, float]]] = {
    "logistics": {
        "volume_per_day": (50, 200, 600),
        "manual_minutes_per_unit": (6, 8, 12),
        "target_minutes_per_unit": (3, 4, 6),
        "wage_per_hour": (1500, 2500, 4000),
        "failure_rate": (0.04, 0.08, 0.15),
        "cost_per_failure": (800, 1500, 3000)},
    "recruitment": {
        "volume_per_day": (20, 80, 250),
        "manual_minutes_per_unit": (6, 10, 15),
        "target_minutes_per_unit": (3, 5, 8),
        "wage_per_hour": (2000, 3000, 5000),
        "failure_rate": (0.05, 0.10, 0.20),
        "cost_per_failure": (500, 1000, 2500)},
    "salon": {
        "volume_per_day": (5, 15, 40),
        "manual_minutes_per_unit": (4, 7, 12),
        "target_minutes_per_unit": (2, 3, 5),
        "wage_per_hour": (1000, 1800, 3000),
        "failure_rate": (0.05, 0.12, 0.25),
        "cost_per_failure": (1000, 2500, 5000)},
    "ecommerce": {
        "volume_per_day": (20, 100, 400),
        "manual_minutes_per_unit": (4, 7, 12),
        "target_minutes_per_unit": (2, 3.5, 6),
        "wage_per_hour": (1500, 2500, 4000),
        "failure_rate": (0.03, 0.07, 0.15),
        "cost_per_failure": (1000, 2000, 4000)},
    "food": {
        "volume_per_day": (100, 500, 1500),
        "manual_minutes_per_unit": (3, 5, 9),
        "target_minutes_per_unit": (1.5, 2.5, 5),
        "wage_per_hour": (1200, 2000, 3500),
        "failure_rate": (0.03, 0.06, 0.12),
        "cost_per_failure": (800, 1500, 3000)},
    "media": {
        # Unit is an article (or ad campaign when research says so):
        # editorial/ad-ops handling minutes, not salon booking minutes.
        "volume_per_day": (20, 60, 150),
        "manual_minutes_per_unit": (25, 45, 90),
        "target_minutes_per_unit": (15, 25, 50),
        "wage_per_hour": (2500, 4000, 6500),
        "failure_rate": (0.05, 0.10, 0.20),
        "cost_per_failure": (2000, 5000, 15000)},
    "fintech": {
        "volume_per_day": (100, 500, 2000),
        "manual_minutes_per_unit": (3, 6, 12),
        "target_minutes_per_unit": (1.5, 3, 6),
        "wage_per_hour": (2500, 4000, 6500),
        "failure_rate": (0.02, 0.05, 0.12),
        "cost_per_failure": (1000, 3000, 10000)},
    "health": {
        "volume_per_day": (20, 80, 250),
        "manual_minutes_per_unit": (6, 12, 25),
        "target_minutes_per_unit": (3, 6, 12),
        "wage_per_hour": (2000, 3500, 6000),
        "failure_rate": (0.04, 0.09, 0.18),
        "cost_per_failure": (1500, 4000, 12000)},
    "education": {
        "volume_per_day": (10, 50, 200),
        "manual_minutes_per_unit": (6, 12, 25),
        "target_minutes_per_unit": (3, 6, 12),
        "wage_per_hour": (1800, 3000, 5000),
        "failure_rate": (0.05, 0.12, 0.25),
        "cost_per_failure": (1000, 3000, 8000)},
    "generic operations": {
        "volume_per_day": (10, 50, 200),
        "manual_minutes_per_unit": (5, 9, 15),
        "target_minutes_per_unit": (2.5, 4.5, 8),
        "wage_per_hour": (1500, 2500, 4000),
        "failure_rate": (0.03, 0.08, 0.15),
        "cost_per_failure": (800, 1500, 3000)},
}
_WORKFLOW_UNIT = {"logistics": "order", "recruitment": "applicant",
                  "salon": "booking", "ecommerce": "order",
                  "food": "order", "media": "article",
                  "fintech": "transaction", "health": "patient visit",
                  "education": "student application",
                  "generic operations": "request"}
_ESTIMATE_RATIONALE = {
    "volume_per_day": "Daily repeatable units. Sized from public scale "
                      "signals when found, otherwise the workflow "
                      "benchmark range for a mid-size operator.",
    "manual_minutes_per_unit": "Staff minutes one unit takes end to end "
                               "today across intake, checking, chasing "
                               "and reconciliation.",
    "target_minutes_per_unit": "Pilot target after one intake queue and "
                               "an exception desk remove repeat checking "
                               "and chasing. A target, not a promise.",
    "wage_per_hour": "Fully loaded staff cost per hour for the people "
                     "doing this handling (pay, overhead, supervision).",
    "failure_rate": "Share of units needing exception or rework handling: "
                    "delays, duplicates, no-shows, refunds, failed units.",
    "cost_per_failure": "Blended cost of one failure: rework time, "
                        "refund/rescue cost and lost-customer risk.",
}
_WORKFLOW_UNITS = {
    "logistics": {"order", "delivery", "shipment", "parcel"},
    "recruitment": {"applicant", "candidate", "application"},
    "salon": {"booking", "appointment"},
    "ecommerce": {"order"},
    "food": {"order", "meal"},
    "media": {"article", "ad campaign", "campaign", "story", "video", "post"},
    "fintech": {"transaction", "application", "account"},
    "health": {"patient visit", "appointment", "test", "patient"},
    "education": {"student application", "application", "enrolment",
                  "enrollment", "student"},
}
_WORKFLOW_RATIONALE = {
    "media": {
        "volume_per_day": "Articles (or ad campaigns) published/launched "
                          "per day across desks and channels.",
        "manual_minutes_per_unit": "Editorial and ad-ops handling minutes "
                                   "per unit: assignment, asset and rights "
                                   "checks, approvals, publishing, reporting. "
                                   "Excludes original reporting/writing time.",
        "target_minutes_per_unit": "Pilot target after one editorial/ad-ops "
                                   "queue and approval checklist remove "
                                   "repeat checking and chasing.",
        "wage_per_hour": "Fully loaded hourly cost of editorial/ad-ops "
                         "staff doing this handling.",
        "failure_rate": "Share of units needing correction, takedown, "
                        "rework or advertiser make-good handling.",
        "cost_per_failure": "Blended cost of one failure: correction and "
                            "make-good time, missed ad slot, advertiser "
                            "credit and trust risk."},
}
_ESTIMATE_CAPS = {
    "volume_per_day": (0.1, 1_000_000), "manual_minutes_per_unit": (0.1, 480),
    "target_minutes_per_unit": (0, 480), "wage_per_hour": (1, 1_000_000),
    "failure_rate": (0, 1), "cost_per_failure": (0, 10_000_000)}


def _scale_signals(text: str) -> dict[str, Any]:
    """Public scale clues that can size volume without asking the user."""
    lowered = text.lower()
    signals: dict[str, Any] = {}
    explicit = re.search(
        r"(\d[\d,]*(?:\.\d+)?)\s*(?:orders|bookings|deliveries|applications|"
        r"customers|clients|requests|tickets)\s*(?:per|a|/)\s*day", lowered)
    if explicit:
        signals["units_per_day"] = float(explicit.group(1).replace(",", ""))
        signals["units_per_day_text"] = explicit.group(0)
    for key, pattern in (
            ("locations", r"(\d[\d,]*)\s*(?:locations|branches|stores|outlets|hubs)"),
            ("employees", r"(\d[\d,]*)\s*(?:employees|staff|team members)"),
            ("riders", r"(\d[\d,]*)\s*(?:riders|drivers|couriers)"),
            ("reviews", r"(\d[\d,]*)\s*(?:reviews|ratings)")):
        match = re.search(pattern, lowered)
        if match:
            signals[key] = float(match.group(1).replace(",", ""))
            signals[key + "_text"] = match.group(0)
    return signals


def _valid_range(value: Any, field_name: str) -> tuple[float, float, float] | None:
    try:
        if isinstance(value, dict):
            low, base, high = (float(value["low"]), float(value["base"]),
                               float(value["high"]))
        else:
            low, base, high = (float(value[0]), float(value[1]),
                               float(value[2]))
    except (TypeError, ValueError, KeyError, IndexError):
        return None
    floor, cap = _ESTIMATE_CAPS[field_name]
    low, base, high = (min(max(low, floor), cap), min(max(base, floor), cap),
                       min(max(high, floor), cap))
    if not (low <= base <= high) or base <= 0 and field_name not in (
            "target_minutes_per_unit", "failure_rate", "cost_per_failure"):
        return None
    return low, base, high


def estimate_drivers(inp: Inputs, workflow: str, text: str,
                     research: dict[str, Any] | None = None,
                     ) -> tuple[Inputs, dict[str, Any], dict[str, Inputs]]:
    """Estimate every cost driver as a range; overrides win exactly.

    Returns (base inputs, estimates report, scenario inputs). Low scenario
    is the conservative end (low volume/minutes/wage/failure, high target
    minutes); high is the opposite. Deterministic maths then runs on all
    three, so the saving is quoted as a range, not a point of false
    precision.
    """
    research = research or {}
    bench = ESTIMATE_BENCHMARKS.get(workflow,
                                    ESTIMATE_BENCHMARKS["generic operations"])
    signals = _scale_signals(" ".join(
        [text, str(research.get("summary", "")),
         " ".join(str(s) for s in research.get("scale_signals") or [])]))
    research_estimates = research.get("estimates") or {}
    research_workflow = _normalize_workflow(research.get("workflow_type"))
    if research_workflow and research_workflow != workflow:
        research_estimates = {}  # never blend another type's drivers
    mode = research.get("mode", "none")
    estimates: dict[str, Any] = {}
    ranges: dict[str, tuple[float, float, float]] = {}
    for name in REQUIRED_COST_INPUTS:
        low, base, high = bench[name]
        basis = f"{workflow} workflow benchmark range"
        rationale = _WORKFLOW_RATIONALE.get(workflow, {}).get(
            name, _ESTIMATE_RATIONALE[name])
        candidate = research_estimates.get(name)
        candidate_range = _valid_range(
            candidate.get("range", candidate) if isinstance(candidate, dict)
            else candidate, name)
        if candidate_range:
            low, base, high = candidate_range
            basis = ("Gemini research estimate, grounded in web sources"
                     if mode == "grounded" else
                     "Gemini knowledge estimate, UNVERIFIED")
            if isinstance(candidate, dict) and candidate.get("rationale"):
                rationale = str(candidate["rationale"])[:400]
        if name == "volume_per_day" and not candidate_range and signals.get("units_per_day"):
            seen = signals["units_per_day"]
            low, base, high = seen * 0.5, seen, seen * 1.5
            basis = (f"public scale signal: '{signals['units_per_day_text']}'"
                     " (range is half to one-and-a-half times it)")
        elif name == "volume_per_day" and not candidate_range and signals.get("locations"):
            factor = min(signals["locations"], 20)
            low, base, high = low * factor, base * factor, high * factor
            basis = (f"benchmark scaled by public footprint: "
                     f"'{signals['locations_text']}'")
        overridden = name in inp.supplied_fields
        if overridden:
            value = float(getattr(inp, name))
            low = base = high = value
            basis = "manual override supplied by the user"
        # Rationale must cite the triangulation signal behind the driver.
        proc = process_observation(text)
        rev = review_signals(text)
        head = headcount_signals(text)
        cite = {
            "volume_per_day": (
                "Scale signals: " + (", ".join(
                    f"{k}={v:g}" for k, v in signals.items()
                    if isinstance(v, (int, float))) or
                    "none detected in fetched/research text") + "."),
            "manual_minutes_per_unit": (
                f"Process observation: {proc['visible_step_count']} visible "
                f"steps ({', '.join(proc['visible_steps']) or 'none seen'}), "
                f"channels {', '.join(proc['support_channels']) or 'none seen'}. "
                + proc["manual_channel_risk"] + "."),
            "target_minutes_per_unit": (
                "Target assumes the visible steps above collapse into one "
                "queue with an exception desk; competitor compare (when "
                "fetched) is the outside proof this is achievable."),
            "wage_per_hour": (
                "Headcount signal: employees="
                + (f"{head['employees']:g}" if head["employees"] else "unknown")
                + f", hiring={head['hiring_signal']}, support/ops hiring="
                + f"{head['support_ops_hiring']}"
                + (f", salary clue: {head['salary_signal']}"
                   if head["salary_signal"] else
                   ", no salary clue in fetched text") + "."),
            "failure_rate": "Review mining: " + rev["failure_signal"] + ".",
            "cost_per_failure": (
                "Refund/failure handling: "
                + (proc["refund_policy"] or
                   "no refund policy found in fetched text")
                + ". Pricing signals cap believable failure cost; see "
                  "revenue sanity check."),
        }[name]
        if cite not in rationale:
            rationale = (rationale + " " + cite)[:700]
        ranges[name] = (low, base, high)
        estimates[name] = {
            "low": low, "base": base, "high": high,
            "basis": basis, "rationale": rationale,
            "overridden": overridden,
            "verified": False,
            "note": "Estimate, not company data. Verify with the business.",
        }
    # Researched/benchmark ranges are estimates, so crossing manual and
    # target ranges must be repaired, never surfaced as a user error.
    # Only two explicit overrides can be genuinely contradictory.
    manual_overridden = "manual_minutes_per_unit" in inp.supplied_fields
    target_overridden = "target_minutes_per_unit" in inp.supplied_fields
    range_repairs: list[str] = []
    if manual_overridden and target_overridden:
        if inp.target_minutes_per_unit > inp.manual_minutes_per_unit:
            raise ValueError(
                "Your target minutes override is higher than your manual "
                "minutes override. Lower the target or raise manual "
                "minutes, then try again.")
    elif target_overridden:
        # Preserve the user's exact target by lifting the researched
        # manual range above it (target = at most 90% of manual).
        floor = (inp.target_minutes_per_unit / 0.9
                 if inp.target_minutes_per_unit > 0 else 0.0)
        repaired_manual = tuple(
            max(value, floor)
            for value in ranges["manual_minutes_per_unit"])
        if repaired_manual != ranges["manual_minutes_per_unit"]:
            ranges["manual_minutes_per_unit"] = repaired_manual
            estimates["manual_minutes_per_unit"].update(
                zip(("low", "base", "high"), repaired_manual))
            note = ("Manual range lifted above the explicit target "
                    "override so the target stays exact.")
            estimates["manual_minutes_per_unit"]["rationale"] = (
                estimates["manual_minutes_per_unit"]["rationale"]
                + " " + note)[:700]
            range_repairs.append(note)
    else:
        repaired_target = tuple(
            min(target, manual * 0.9)
            for target, manual in zip(
                ranges["target_minutes_per_unit"],
                ranges["manual_minutes_per_unit"]))
        if repaired_target != ranges["target_minutes_per_unit"]:
            ranges["target_minutes_per_unit"] = repaired_target
            estimates["target_minutes_per_unit"].update(
                zip(("low", "base", "high"), repaired_target))
            note = ("Crossing target range clamped to 90% of the "
                    "corresponding manual-minutes estimate.")
            estimates["target_minutes_per_unit"]["rationale"] = (
                estimates["target_minutes_per_unit"]["rationale"]
                + " " + note)[:700]
            range_repairs.append(note)
    research_unit = _clean_unit(research.get("unit"))
    if research_unit and workflow in _WORKFLOW_UNITS and \
            research_unit not in _WORKFLOW_UNITS[workflow]:
        research_unit = ""  # e.g. media + booking: discard, use article
    unit = inp.unit if "unit" in inp.supplied_fields else \
        research_unit or _WORKFLOW_UNIT.get(workflow, inp.unit)
    base_inp = replace(
        inp, unit=unit,
        **{name: ranges[name][1] for name in REQUIRED_COST_INPUTS})
    # Conservative low: least saving. Target minutes run opposite: the
    # low-saving end keeps target minutes high.
    low_inp = replace(
        base_inp,
        volume_per_day=ranges["volume_per_day"][0],
        manual_minutes_per_unit=ranges["manual_minutes_per_unit"][0],
        target_minutes_per_unit=min(
            ranges["target_minutes_per_unit"][2],
            ranges["manual_minutes_per_unit"][0]),
        wage_per_hour=ranges["wage_per_hour"][0],
        failure_rate=ranges["failure_rate"][0],
        cost_per_failure=ranges["cost_per_failure"][0])
    high_inp = replace(
        base_inp,
        volume_per_day=ranges["volume_per_day"][2],
        manual_minutes_per_unit=ranges["manual_minutes_per_unit"][2],
        target_minutes_per_unit=ranges["target_minutes_per_unit"][0],
        wage_per_hour=ranges["wage_per_hour"][2],
        failure_rate=ranges["failure_rate"][2],
        cost_per_failure=ranges["cost_per_failure"][2])
    # An override must hold in every scenario, target included.
    for name in REQUIRED_COST_INPUTS:
        if name in inp.supplied_fields:
            value = float(getattr(inp, name))
            low_inp = replace(low_inp, **{name: value})
            high_inp = replace(high_inp, **{name: value})
    # Scenario pairings can still cross (low pairs manual-low with
    # target-high), so clamp each researched scenario independently.
    # Explicit target overrides are already preserved above.
    if not target_overridden:
        clamped = {}
        for label, scenario in (("low", low_inp), ("base", base_inp),
                                ("high", high_inp)):
            cap = scenario.manual_minutes_per_unit * 0.9
            if scenario.target_minutes_per_unit > cap:
                scenario = replace(scenario,
                                   target_minutes_per_unit=cap)
                range_repairs.append(
                    f"{label} scenario target clamped to 90% of its "
                    "manual minutes.")
            clamped[label] = scenario
        low_inp, base_inp, high_inp = (
            clamped["low"], clamped["base"], clamped["high"])
    report = {
        "method": "Independent estimate: public website/research evidence "
                  "first, workflow benchmark ranges where evidence is "
                  "thin. Every driver is a low/base/high range with "
                  "rationale; manual inputs only override.",
        "workflow": workflow, "unit": unit,
        "scale_signals": signals, "drivers": estimates,
        "research_mode": mode, "range_repairs": range_repairs,
    }
    return base_inp, report, {"low": low_inp, "base": base_inp,
                              "high": high_inp}


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def money(value: float, currency: str) -> str:
    symbol = {"NGN": "₦", "USD": "$", "GBP": "£", "EUR": "€"}.get(currency.upper(), "")
    if symbol:
        return f"{symbol}{value:,.2f}"
    return f"{currency.upper()} {value:,.2f}"


def money_compact(value: float, currency: str) -> str:
    """Card/bar label: ₦22.1m, not ₦22,100,000.00 overflowing its card.

    Exact figures stay available via money() (title attribute in the UI,
    full markdown report); this only shortens the display label. Small
    per-unit figures keep full precision.
    """
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return money(0.0, currency)
    if amount != amount or amount in (float("inf"), float("-inf")) \
            or abs(amount) < 100_000:
        return money(amount, currency)
    symbol = {"NGN": "₦", "USD": "$", "GBP": "£", "EUR": "€"}.get(
        currency.upper(), "")
    prefix = symbol or currency.upper() + " "
    sign = "-" if amount < 0 else ""
    scaled = abs(amount)
    suffix = ""
    for divisor, label in ((1_000_000_000, "bn"), (1_000_000, "m"),
                           (1_000, "k")):
        if scaled >= divisor:
            scaled, suffix = scaled / divisor, label
            break
    # 999,999 must read ₦1m, never ₦1000k.
    if scaled >= 999.995 and suffix == "k":
        scaled, suffix = scaled / 1000, "m"
    elif scaled >= 999.995 and suffix == "m":
        scaled, suffix = scaled / 1000, "bn"
    text = f"{scaled:.2f}".rstrip("0").rstrip(".")
    return f"{sign}{prefix}{text}{suffix}"


def volume_sanity(workflow: str, estimates: dict[str, Any],
                  scenarios: dict[str, Any],
                  signals: dict[str, Any], unit: str,
                  currency: str) -> dict[str, Any]:
    """Warn when estimated volume makes the monthly headline implausible.

    A huge monthly saving is usually a volume/geography error (global
    volume pitched as local, or a stress high treated as real), not a
    bigger opportunity. Warns only; never rewrites the maths, same rule
    as revenue_sanity.
    """
    drivers = (estimates or {}).get("drivers") or {}
    volume = drivers.get("volume_per_day") or {}
    low_v = float(volume.get("low") or 0)
    base_v = float(volume.get("base") or 0)
    high_v = float(volume.get("high") or 0)
    overridden = bool(volume.get("overridden"))
    bench = ESTIMATE_BENCHMARKS.get(
        workflow, ESTIMATE_BENCHMARKS["generic operations"])
    bench_low, bench_base, bench_high = bench["volume_per_day"]
    scale = (signals or {}).get("scale") or {}
    detected = scale.get("detected") or {}
    corroborated = bool(scale.get("signals")) or any(
        isinstance(v, (int, float)) for v in detected.values())
    monthly = {label: float((scenarios.get(label) or {}).get(
        "conservative_monthly_saving") or 0)
        for label in ("low", "base", "high")}
    spread = (monthly["high"] / monthly["low"]
              if monthly["low"] > 0 and monthly["high"] > 0 else None)
    warnings: list[str] = []
    if not overridden and base_v > bench_high * 3:
        warnings.append(
            f"Base volume {base_v:,.0f} {unit}s/day is "
            f"{base_v / bench_high:.0f}x the {workflow} benchmark high "
            f"({bench_high:,.0f}/day). Check the geography/scope: this "
            "looks like global or multi-city volume, and the monthly "
            "saving scales with it. Verify local volume before quoting "
            f"{money_compact(monthly['base'], currency)}/month.")
    elif not overridden and base_v > bench_high and not corroborated:
        warnings.append(
            f"Base volume {base_v:,.0f} {unit}s/day exceeds the "
            f"{workflow} benchmark high ({bench_high:,.0f}/day) with no "
            "scale signal (locations, staff, riders, stated volume) "
            "corroborating it. Treat the monthly saving as unproven "
            "until volume is confirmed.")
    if not overridden and high_v > bench_high * 10:
        warnings.append(
            f"High-scenario volume {high_v:,.0f} {unit}s/day is "
            f"{high_v / bench_high:.0f}x the benchmark high; the high "
            f"monthly figure ({money_compact(monthly['high'], currency)}) "
            "is a stress bound, not a quotable saving.")
    # Volume must also fit the physical footprint when one was detected.
    for key, cap, noun in (("locations", 1000, "location"),
                           ("riders", 60, "rider"),
                           ("employees", 250, "employee")):
        count = detected.get(key)
        if not overridden and isinstance(count, (int, float)) \
                and count > 0 and base_v / count > cap:
            warnings.append(
                f"Base volume implies {base_v / count:,.0f} {unit}s per "
                f"{noun} per day ({base_v:,.0f}/day over {count:,.0f} "
                f"{key}), above a plausible {cap:,}. Volume or footprint "
                "is overstated; verify both.")
    huge = 10_000_000 if currency.upper() == "NGN" else 100_000
    if monthly["base"] >= huge and not warnings:
        warnings.append(
            f"Base conservative saving is "
            f"{money_compact(monthly['base'], currency)}/month, driven "
            f"by {base_v:,.0f} {unit}s/day. A monthly figure this large "
            "stands or falls on volume: confirm it, and the geography "
            "it covers, before quoting.")
    if spread is not None and spread >= 20:
        warnings.append(
            f"Scenario spread is {spread:,.0f}x from low "
            f"({money_compact(monthly['low'], currency)}/month) to high "
            f"({money_compact(monthly['high'], currency)}/month) because "
            "all drivers move together. The headline monthly saving is "
            "unstable until volume is confirmed; quote the range, not "
            "the base alone.")
    return {
        "status": "warning" if warnings else "ok",
        "warnings": warnings,
        "warning": " ".join(warnings),
        "volume_per_day_range": [low_v, base_v, high_v],
        "benchmark_volume_per_day_range": [bench_low, bench_base,
                                           bench_high],
        "scale_corroborated": corroborated,
        "scenario_spread_ratio": round(spread, 2) if spread else None,
        "conservative_monthly_saving": monthly,
        "note": "Warns only; volume and maths are unchanged.",
    }


# Cost drivers that must be supplied explicitly in the web/API flow.
# Without them any figure would be invented, so the agent asks instead.
REQUIRED_COST_INPUTS = ("volume_per_day", "manual_minutes_per_unit",
                        "target_minutes_per_unit", "wage_per_hour",
                        "failure_rate", "cost_per_failure")
_INPUT_QUESTIONS = {
    "volume_per_day": "How many repeatable units per day, split by channel?",
    "manual_minutes_per_unit": "How many staff minutes does one unit take today, end to end?",
    "target_minutes_per_unit": "What minutes-per-unit target should the pilot aim for?",
    "wage_per_hour": "What is the fully-loaded staff cost per hour?",
    "failure_rate": "What share of units need exception/rework handling (0 to 1)?",
    "cost_per_failure": "What does one failure cost: rework, refund, rescue, lost customer?",
}


def _level0_fields(inp: Inputs, pages: list[dict[str, Any]],
                   outside_text: str,
                   research: dict[str, Any] | None = None,
                   ) -> dict[str, Any]:
    """Evidence (sourced) kept strictly separate from inference/assumption."""
    research = research or {}
    evidence = extract_evidence(pages, inp.notes)
    if research.get("mode") == "grounded":
        for item in research.get("evidence") or []:
            if isinstance(item, dict) and item.get("snippet"):
                evidence.append({
                    "source": str(item.get("source") or "Gemini grounded search"),
                    "snippet": str(item["snippet"])[:240],
                    "signals": "grounded research"})
        for source in research.get("sources") or []:
            if isinstance(source, dict) and source.get("url"):
                evidence.append({
                    "source": str(source["url"]),
                    "snippet": str(source.get("title") or source["url"])[:240],
                    "signals": "grounded source"})
    competitors = extract_competitors(" ".join([inp.notes, outside_text]))
    for c in competitors:
        c.setdefault("label", "evidenced in public/supplied text")
    seen_names = {c["name"].strip().lower() for c in competitors}
    mode = research.get("mode")
    if mode in ("grounded", "knowledge_unverified"):
        for item in research.get("competitors") or []:
            if isinstance(item, dict) and item.get("name"):
                name = str(item["name"]).strip()[:60]
                basis = str(item.get("basis") or "").strip()[:240]
                source = str(item.get("source") or "").strip()[:240]
            elif isinstance(item, str) and item.strip():
                name, basis, source = item.strip()[:60], "", ""
            else:
                continue
            if not name or name.lower() in seen_names or \
                    name.lower() == inp.brand.strip().lower():
                continue
            seen_names.add(name.lower())
            if mode == "grounded":
                label = "grounded research"
                detail = basis or "direct competitor in the same market"
                if source:
                    detail += f" (source: {source})"
            else:
                label = "likely competitor, model knowledge UNVERIFIED"
                detail = basis or ("direct competitor in the same market "
                                   "and geography")
            website_c = str(item.get("website") or "").strip() \
                if isinstance(item, dict) else ""
            competitors.append({"name": name, "basis": detail,
                                "label": label,
                                **({"source": source} if source else {}),
                                **({"website": website_c}
                                   if website_c.startswith(
                                       ("http://", "https://")) else {})})
    return {
        "pages_checked": [{"url": pg["url"], "title": pg.get("title", "")}
                          for pg in pages],
        "evidence": evidence[:32],
        "competitors": competitors,
        "competitors_note": "Competitors are matched on similar scale, "
                            "same areas served and same customer/job; "
                            "basis states the scale and area match. They "
                            "are market context only and are "
                            "never used in the cost maths or savings. Each "
                            "is labelled: evidenced in public/supplied "
                            "text, grounded research, or likely competitor "
                            "from model knowledge (UNVERIFIED).",
        "research": research or {
            "mode": "none", "provider": None, "sources": [],
            "summary": "", "identified": None, "operational": None,
            "note": "No Gemini research was available for this run."},
    }


def _research_unavailable(research: dict[str, Any] | None) -> bool:
    return bool(research and research.get("unavailable"))


def _research_failure_summary(research: dict[str, Any] | None) -> str:
    failures = (research or {}).get("failures") or []
    parts = []
    for f in failures[:6]:
        if not isinstance(f, dict):
            continue
        route = " ".join(x for x in (
            str(f.get("provider") or ""),
            str(f.get("research_mode") or "")) if x)
        parts.append(
            (route + ": " if route else "")
            + str(f.get("detail") or f.get("kind") or "failed")
            + f" ({f.get('status_class', 'unknown')}, "
              f"{f.get('attempts', 1)} attempt"
            + ("s" if f.get("attempts", 1) != 1 else "") + ")")
    return "; ".join(parts)


def _refusal_report(inp: Inputs, classification: dict[str, Any],
                    reason: str, missing: list[str],
                    fetch_error: str = "",
                    pages: list[dict[str, Any]] | None = None,
                    outside_text: str = "",
                    research: dict[str, Any] | None = None) -> dict[str, Any]:
    questions = []
    if classification["site_type"] == "personal portfolio":
        questions.insert(0, "Is there an operating business behind this site "
                            "with repeatable units to cost, or is it a "
                            "personal portfolio only?")
    elif not classification["operational"]:
        questions.insert(0, "What repeatable operation runs here (orders, "
                            "bookings, applications), and where is it "
                            "evidenced publicly?")
    questions += [
        "Where does work wait longest, and who notices first?",
        "Which system is the current source of truth, if any?",
        "Who owns exceptions today, and how are they reported?",
    ]
    unavailable = _research_unavailable(research)
    failure_summary = _research_failure_summary(research)
    return {
        "brand": inp.brand,
        "website": inp.website,
        "status": "needs_qualification",
        "research_unavailable": unavailable,
        "cost_model": None,
        "workflow_type": classification["site_type"],
        "site_classification": classification,
        "plain_verdict": "No cost model. " + reason,
        "refusal_reason": reason,
        **({"fetch_error": fetch_error} if fetch_error else {}),
        "evidence_gaps": (
            ["Website could not be read: " + fetch_error] if fetch_error else []
        ) + (["No public pages were checked."] if not pages else [])
        + ([("Research unavailable: " + failure_summary
             if failure_summary else
             "Research unavailable; no research route answered.")
            + ". Retry in a minute, or add the website/notes so the "
              "agent can classify from public pages."]
           if unavailable else
           ["Gemini research could not identify an operational "
            "business from the name alone."]
           if research and not research.get("identified") else []),
        "missing_inputs": [],
        "estimates": None,
        "inputs": asdict(inp),
        "evidence_signals": detect_signals(
            " ".join([inp.brand, inp.website, inp.notes, outside_text])),
        "outside_in_signals": outside_in_signals(
            " ".join([inp.notes, outside_text]), research, bool(pages)),
        "revenue_sanity": {"status": "unknown",
                           "warning": "No cost model, so no revenue cap "
                                      "check was run."},
        "volume_sanity": {"status": "unknown", "warnings": [],
                          "warning": "No cost model, so no volume "
                                     "sanity check was run."},
        "competitor_compare": {"status": "none", "competitor": None,
                               "note": "No model; competitor compare "
                                       "not run."},
        **_level0_fields(inp, pages or [], outside_text, research),
        "workflow_inference": [],
        "current_workflow": [],
        "likely_cost_leaks": [],
        "optimized_workflow": [],
        "assumptions": [
            ("No cost model was built because research was unavailable, "
             "not because the business was found non-operational. Retry "
             "research, or supply a website/notes for classification "
             "from public pages. No domain was guessed."
             if unavailable else
             "No cost model was built: no operational business with "
             "repeatable units could be evidenced from the name, website, "
             "notes or research. The agent estimates drivers only after "
             "that gate; it does not invent a business to cost."),
        ],
        "qualification_questions": questions,
        "pilot_plan": [],
        "guardrails": [
            "Outside data only until the business grants access.",
            "No customer message is sent without human approval.",
            "Assumptions are labelled; model figures are never presented as company data.",
        ],
    }


def build_report(inp: Inputs, outside_text: str = "",
                 website_fetched: bool = False, fetch_error: str = "",
                 require_explicit_inputs: bool = False,
                 pages: list[dict[str, Any]] | None = None,
                 research: dict[str, Any] | None = None,
                 competitor_pages: list[dict[str, Any]] | None = None,
                 competitor_fetch_error: str = "") -> dict[str, Any]:
    """Name-first teardown: research/classify, estimate ranges, then maths.

    require_explicit_inputs is accepted for backwards compatibility and
    ignored: manual drivers are optional overrides now, never a gate.
    """
    pages = pages or []
    research = research or {}
    if not inp.brand.strip():
        raise ValueError("brand is required")
    research_text = " ".join([
        str(research.get("summary", "")),
        " ".join(str(x.get("snippet", "")) if isinstance(x, dict) else str(x)
                 for x in research.get("evidence") or []),
        " ".join(str(x) for x in research.get("scale_signals") or []),
        str(research.get("workflow_type", ""))])
    combined = " ".join([inp.brand, inp.website, inp.notes, outside_text,
                         research_text])
    classification = classify_site(
        " ".join([inp.notes, outside_text, research_text]),
        inp.brand, inp.website)
    # Research identity/workflow/unit is the single source of truth.
    # Keyword classification is only fallback/conflict check: on
    # conflict trust identified research, never blend drivers/unit
    # from the keyword type (Pulse media != salon bookings).
    research_workflow = _normalize_workflow(research.get("workflow_type"))
    keyword_type = classification["site_type"]
    classification_conflict = ""
    if research.get("identified") and research_workflow in WORKFLOW_TEMPLATES:
        if keyword_type not in (research_workflow,
                                "unknown / insufficient evidence"):
            classification_conflict = (
                f"Keyword classification suggested '{keyword_type}' but "
                f"identified research says '{research_workflow}'; "
                "research was trusted and no drivers/unit were blended "
                "from the keyword type.")
        classification = {
            **classification, "site_type": research_workflow,
            "operational": True,
            "reason": "Gemini research identified an operational "
                      f"{research_workflow} business"
                      + (" from grounded web sources."
                         if research.get("mode") == "grounded" else
                         " from model knowledge, UNVERIFIED.")}
    elif research.get("identified") and research_workflow in (
            "personal portfolio", "content / blog"):
        classification = {
            **classification, "site_type": research_workflow,
            "operational": False,
            "reason": "Gemini research identified this as "
                      f"{research_workflow}, not an operational business "
                      "with repeatable units to cost."}
    elif (not classification["operational"]
            and classification["site_type"] not in
            ("personal portfolio", "content / blog")
            and research.get("identified") and research.get("operational")):
        classification = {
            **classification, "site_type": "operational business",
            "operational": True,
            "reason": "Gemini research identified an operational business"
                      + (" from grounded web sources."
                         if research.get("mode") == "grounded" else
                         " from model knowledge, UNVERIFIED.")}
    if not classification["operational"] and \
            _research_unavailable(research) and \
            classification["site_type"] not in (
                "personal portfolio", "content / blog"):
        # A quota/timeout failure is not evidence about the business.
        # Never dress it up as insufficient evidence, and never guess
        # a domain to work around it. A supplied website was already
        # fetched/classified above; if that alone was operational we
        # would not be here.
        summary = _research_failure_summary(research)
        reason = (
            "Research unavailable right now"
            + (f" ({summary})" if summary else "")
            + ". This is a research failure, not a finding that the "
              "business is non-operational or that evidence is "
              "insufficient. Please retry in a minute"
            + (", or check the supplied website"
               if inp.website and fetch_error else
               ", or add the official website or a short note so the "
               "agent can classify from public pages")
            + ". No domain was guessed.")
        if inp.website and fetch_error:
            reason = (f"The website could not be read ({fetch_error}). "
                      + reason)
        return _refusal_report(
            inp, classification, reason, [], fetch_error=fetch_error,
            pages=pages, outside_text=outside_text, research=research)
    if inp.website and fetch_error and not classification["operational"]:
        return _refusal_report(
            inp, classification,
            f"The website could not be read ({fetch_error}) and research "
            "could not identify an operational business from the name "
            "alone. Check the name/URL or add a short note describing "
            "the operation.", [], fetch_error=fetch_error, pages=pages,
            outside_text=outside_text, research=research)
    if not classification["operational"]:
        return _refusal_report(inp, classification,
                               classification["reason"], [],
                               fetch_error=fetch_error, pages=pages,
                               outside_text=outside_text, research=research)

    if research.get("identified") and research_workflow in WORKFLOW_TEMPLATES:
        workflow_name = research_workflow
    elif classification["site_type"] in WORKFLOW_TEMPLATES:
        workflow_name = classification["site_type"]
    else:
        workflow_name, _ = detect_workflow(combined)
    template = WORKFLOW_TEMPLATES.get(workflow_name, GENERIC)
    base_inp, estimates, scenario_inputs = estimate_drivers(
        inp, workflow_name, combined, research)
    scenarios = {label: asdict(build_cost_model(s_inp))
                 for label, s_inp in scenario_inputs.items()}
    model = scenarios["base"]
    # Sensitivity is now the real low/base/high scenario maths, not a
    # made-up factor applied to the base case.
    model["sensitivity"] = {
        label: {"units_per_month": scenarios[label]["units_per_month"],
                "conservative_saving_per_unit":
                    scenarios[label]["conservative_saving_per_unit"],
                "conservative_monthly_saving":
                    scenarios[label]["conservative_monthly_saving"]}
        for label in ("low", "base", "high")}
    model["scenarios"] = {**scenarios, "base": dict(scenarios["base"])}
    signals = detect_signals(combined)
    outside_signals = outside_in_signals(combined, research, bool(pages))
    revenue_check = revenue_sanity(outside_signals, model, base_inp.unit,
                                   base_inp.currency)
    volume_check = volume_sanity(workflow_name, estimates, scenarios,
                                 outside_signals, base_inp.unit,
                                 base_inp.currency)
    drivers = estimates["drivers"]
    def _driver_line(name: str, fmt: str = "{:g}") -> str:
        d = drivers[name]
        return (f"{name}: low {fmt.format(d['low'])}, base "
                f"{fmt.format(d['base'])}, high {fmt.format(d['high'])}. "
                f"Basis: {d['basis']}. {d['rationale']}")
    gaps = []
    if classification_conflict:
        gaps.append(classification_conflict)
    if fetch_error:
        gaps.append("Supplied website could not be read: " + fetch_error)
    if not pages:
        gaps.append("No public website pages were checked; classification "
                    "rests on research and/or supplied notes.")
    if research.get("cached"):
        gaps.append(
            "Research served from the in-memory cache (age "
            f"{research.get('cache_age_seconds', 0):g}s of a "
            f"{research.get('cache_ttl_seconds', 21600):g}s TTL); "
            "re-run after expiry for fresh research.")
    if research.get("mode") == "knowledge_unverified":
        gaps.append("Gemini research is model knowledge, UNVERIFIED by "
                    "web sources. Treat identification and estimates as "
                    "provisional until checked.")
        if research.get("failures"):
            summary = _research_failure_summary(research)
            if summary:
                gaps.append("Some research routes failed "
                            f"({summary}); the UNVERIFIED knowledge "
                            "result above was used.")
    elif research.get("mode") in (None, "none"):
        summary = _research_failure_summary(research)
        gaps.append("Research unavailable"
                    + (f" ({summary})" if summary else "")
                    + "; classification and estimates use supplied "
                      "website/notes evidence plus workflow benchmark "
                      "ranges. Retry research for competitors/signals.")
    if not extract_competitors(" ".join([inp.notes, outside_text])) and \
            not research.get("competitors"):
        gaps.append("No competitor was returned by research; verify the "
                    "competitive set before pitching.")
    if revenue_check["status"] in ("warning", "critical", "unknown"):
        gaps.append("Revenue sanity: " + revenue_check["warning"])
    if volume_check["status"] == "warning":
        gaps.append("Volume sanity: " + volume_check["warning"])
    level0 = _level0_fields(inp, pages, outside_text, research)
    comp_compare = competitor_compare(
        combined, (level0["competitors"] or [None])[0],
        competitor_pages, competitor_fetch_error)
    if comp_compare["status"] == "research_only":
        gaps.append("Competitor workflow compare is research-only: "
                    + comp_compare["note"])
    return {
        "brand": inp.brand,
        "website": inp.website,
        "status": "modelled",
        "plain_verdict": (
            "Operational workflow evidenced. Cost drivers were estimated "
            "independently as low/base/high ranges (see estimates), "
            "deterministic maths ran on each scenario, and a 50% haircut "
            "was applied. Figures are an outside-in model, not company "
            "data."),
        "evidence_gaps": gaps,
        "missing_inputs": [],
        "site_classification": classification,
        "workflow_type": workflow_name,
        "inputs": asdict(base_inp),
        "supplied_overrides": [f for f in REQUIRED_COST_INPUTS
                               if f in inp.supplied_fields],
        "estimates": estimates,
        "evidence_signals": signals,
        "outside_in_signals": outside_signals,
        "revenue_sanity": revenue_check,
        "volume_sanity": volume_check,
        "competitor_compare": comp_compare,
        **level0,
        "workflow_inference": [
            {"stage": stage,
             "basis": "inference from workflow type + public/research "
                      "evidence; confirm with the team"}
            for stage in template["stages"]],
        "current_workflow": template["stages"],
        "likely_cost_leaks": template["leaks"],
        "optimized_workflow": template["optimized"],
        "cost_model": model,
        "assumptions": [
            _driver_line("volume_per_day"),
            _driver_line("manual_minutes_per_unit"),
            _driver_line("target_minutes_per_unit"),
            _driver_line("wage_per_hour"),
            _driver_line("failure_rate", "{:.1%}"),
            _driver_line("cost_per_failure"),
            f"Operating days: {base_inp.operating_days_per_month:g} per "
            "month. Currency: " + base_inp.currency + ".",
            f"Optimized workflow cuts failures by "
            f"{base_inp.failure_reduction:.0%} (pilot target assumption).",
            f"A {base_inp.haircut:.0%} haircut is applied to gross saving "
            "in every scenario before any headline figure is quoted, "
            "because outside-in models overstate.",
            "No internal company data was used. Every estimate above must "
            "be qualified with the business before quoting it as real; "
            "any driver can be overridden with a known figure and the "
            "maths re-runs deterministically.",
        ],
        "qualification_questions": [
            f"Confirm the estimated volume: about "
            f"{drivers['volume_per_day']['base']:g} {base_inp.unit}s per "
            "day, split by channel"
            + (", and confirm the geography it covers, because the "
               "volume sanity check flagged this estimate (see "
               "evidence gaps)?"
               if volume_check["status"] == "warning" else "?"),
            f"Confirm handling time: about "
            f"{drivers['manual_minutes_per_unit']['base']:g} staff minutes "
            f"per {base_inp.unit} today, end to end?",
            "Where does work wait longest, and who notices first?",
            "What does one failure actually cost: rework, refund, "
            "rescue, lost customer?",
            "Which system is the current source of truth, if any?",
            "Who owns exceptions today, and how are they reported?",
        ],
        "pilot_plan": [
            "Days 1-3: confirm volume, channel split, manual minutes, "
            "wage and failure cost with the team. Replace every estimate "
            "with a measured figure and re-run the model.",
            "Days 4-7: one intake queue for one segment or hub only. "
            "Required fields, duplicate check, status in one place.",
            "Days 8-11: exception desk. Auto-flag anything waiting past "
            "the agreed limit, ranked by age and value, human approves "
            "every customer message.",
            f"Days 12-14: measure minutes per {base_inp.unit}, failure rate and "
            "exception age against the baseline. Report low/base/high "
            "and haircut figures side by side.",
            "Kill rule: if confirmed volume or failure cost makes "
            "break-even longer than 90 days, stop and say so plainly.",
            "Scale rule: expand only if the pilot beats the conservative "
            "(low scenario, haircut) saving, not the gross saving.",
        ],
        "guardrails": [
            "Outside data only until the business grants access.",
            "No customer message is sent without human approval.",
            "Estimates are labelled with ranges and rationale; model "
            "figures are never presented as company data.",
        ],
    }


def _evidence_lines(report: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if report.get("pages_checked"):
        lines += ["", "## Public pages checked"]
        lines += [f"- {pg['url']}" + (f" ({pg['title']})" if pg.get("title") else "")
                  for pg in report["pages_checked"]]
    lines += ["", "## Evidence (sourced, not assumption)"]
    if report.get("evidence"):
        lines += [f"- [{e['source']}] {e['snippet']}"
                  for e in report["evidence"]]
    else:
        lines.append("- No sourced evidence snippets yet.")
    lines += ["", "## Competitors"]
    if report.get("competitors"):
        lines += [f"- {c['name']} [{c.get('label', 'competitor')}] "
                  f"({c['basis']})" for c in report["competitors"]]
        if report.get("competitors_note"):
            lines.append(f"- Note: {report['competitors_note']}")
    else:
        lines.append("- Research returned no competitors for this run; "
                     "verify the competitive set before pitching. "
                     "Competitors are context only, never an input to "
                     "the cost maths.")
    return lines


def _signal_lines(report: dict[str, Any]) -> list[str]:
    sig = report.get("outside_in_signals") or {}
    if not sig:
        return []
    lines = ["", "## Outside-in triangulation signals",
             "Proxies only, each labelled. None of this is company data."]
    scale = sig.get("scale") or {}
    lines.append(f"- 1 Scale [{scale.get('label', '')}]: "
                 + ("; ".join(x["signal"] for x in scale.get("signals") or [])
                    or "no scale signal returned")
                 + f". Detected: {scale.get('detected') or 'none'}.")
    pricing = sig.get("pricing") or {}
    lines.append(f"- 2 Pricing/take rate [{pricing.get('label', '')}]: "
                 f"fetched {pricing.get('fetched')}; "
                 f"research {pricing.get('research') or 'none returned'}.")
    rev = report.get("revenue_sanity") or {}
    if rev:
        lines.append(f"- Revenue sanity cap [{rev.get('status')}]: "
                     f"{rev.get('warning', '')}")
    vol = report.get("volume_sanity") or {}
    if vol:
        lines.append(f"- Volume sanity [{vol.get('status')}]: "
                     + (vol.get("warning") or
                        "volume fits benchmark/scale signals."))
    head = sig.get("headcount") or {}
    lines.append(f"- 3 Headcount/hiring [{head.get('label', '')}]: "
                 f"fetched {head.get('fetched')}; "
                 f"research {head.get('research') or 'none returned'}.")
    proc = sig.get("process") or {}
    pf = proc.get("fetched") or {}
    lines.append(f"- 4 Process observation [{proc.get('label', '')}]: "
                 f"channels {pf.get('support_channels')}, visible steps "
                 f"{pf.get('visible_steps')}, refund policy: "
                 f"{pf.get('refund_policy') or 'not found in fetched text'}. "
                 f"Research: {proc.get('research') or 'none returned'}.")
    revs = sig.get("reviews") or {}
    lines.append(f"- Review mining [{revs.get('label', '')}]: "
                 f"fetched {revs.get('fetched')}; "
                 f"research {revs.get('research') or 'none returned'}.")
    comp = report.get("competitor_compare") or {}
    if comp:
        lines.append(f"- 6 Competitor workflow compare "
                     f"[{comp.get('status')}]: {comp.get('competitor') or 'none'}"
                     + (f" ({comp.get('competitor_website')})"
                        if comp.get("competitor_website") else "")
                     + ". " + " ".join(comp.get("differences") or [])
                     + " " + str(comp.get("note", "")))
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    inp = Inputs(**report["inputs"])
    if not report.get("cost_model"):
        cls = report.get("site_classification", {})
        lines = [f"# Level 0 cost teardown: {report['brand']}", ""]
        if report.get("website"):
            lines.append(f"Website: {report['website']}")
        lines += [
            f"Site classification: {cls.get('site_type', report.get('workflow_type', 'unknown'))}",
            "",
            "## Plain verdict",
            "No cost model. " + report.get("refusal_reason", ""),
            "",
            "Inventing volume, minutes or failure costs here would produce "
            "invented savings, so the agent stops and asks instead.",
        ]
        if cls.get("evidence"):
            lines += ["", "## Evidence seen",
                      *[f"- {e}" for e in cls["evidence"]]]
        lines += _evidence_lines(report)
        research = report.get("research") or {}
        if research.get("summary") or research.get("failures"):
            lines += ["", "## Research",
                      f"Mode: {research.get('mode')} - {research.get('note', '')}"]
            if research.get("summary"):
                lines.append(research["summary"])
        lines += ["", "## Qualification questions",
                  *[f"- {q}" for q in report["qualification_questions"]],
                  "", "## Guardrails",
                  *[f"- {g}" for g in report["guardrails"]], ""]
        return "\n".join(lines)
    m = report["cost_model"]
    cur = inp.currency
    lines: list[str] = []
    add = lines.append
    add(f"# Level 0 cost teardown: {report['brand']}")
    add("")
    if report["website"]:
        add(f"Website: {report['website']}")
    add(f"Workflow type detected: {report['workflow_type']}")
    cls = report.get("site_classification", {})
    if cls:
        add(f"Site classification: {cls.get('site_type')} "
            f"(evidence: {', '.join(cls.get('evidence', [])) or 'notes'})")
    add("")
    add("## Plain verdict")
    scen = m.get("scenarios") or {}
    add(
        f"Estimated current cost (base) is {money(m['current_total_per_unit'], cur)} per {inp.unit}. "
        f"Optimized target is {money(m['optimized_total_per_unit'], cur)} per {inp.unit}. "
        f"Gross saving {money(m['gross_saving_per_unit'], cur)} per {inp.unit}; after a "
        f"{inp.haircut:.0%} haircut, conservative saving is "
        f"{money(m['conservative_saving_per_unit'], cur)} per {inp.unit}, about "
        f"{money(m['conservative_monthly_saving'], cur)} per month at "
        f"{m['units_per_month']:,.0f} {inp.unit}s. Across low/base/high "
        f"estimate scenarios the conservative monthly saving ranges "
        f"{money(scen.get('low', m)['conservative_monthly_saving'], cur)} to "
        f"{money(scen.get('high', m)['conservative_monthly_saving'], cur)}. "
        "Drivers were estimated independently (ranges and rationale "
        "below); this is an outside-in model, not company data."
    )
    research = report.get("research") or {}
    if research.get("summary") or research.get("sources"):
        add("")
        add("## Independent research")
        add(f"Mode: {research.get('mode')} - {research.get('note', '')}")
        if research.get("summary"):
            add(research["summary"])
        for source in research.get("sources") or []:
            add(f"- Source: {source.get('title', '')} {source.get('url', '')}")
    estimates = report.get("estimates") or {}
    if estimates.get("drivers"):
        add("")
        add("## Estimated cost drivers (low / base / high)")
        add(estimates.get("method", ""))
        for name, d in estimates["drivers"].items():
            add(f"- {name}: {d['low']:g} / {d['base']:g} / {d['high']:g}"
                + (" (manual override)" if d.get("overridden") else "")
                + f". Basis: {d['basis']}. {d['rationale']}")
    if m["pilot_break_even_units"]:
        add(
            f"A {money(inp.pilot_cost, cur)} pilot breaks even after about "
            f"{m['pilot_break_even_units']:,.0f} {inp.unit}s "
            f"({m['pilot_break_even_days']:.1f} days at modelled volume) on conservative saving."
        )
    lines.extend(_signal_lines(report))
    add("")
    add("## Evidence signals from outside data")
    if report["evidence_signals"]:
        lines.extend(f"- {s}" for s in report["evidence_signals"])
    else:
        add("- None detected yet. Add website text or notes: channels, forms, reviews, delays.")
    add("")
    lines.extend(_evidence_lines(report))
    add("")
    add("## Workflow inference (inferred, confirm with team)")
    add("Stages below are inferred from the workflow type and the evidence "
        "above. They are not observed internal process.")
    add("")
    add("## Current workflow map")
    lines.extend(f"{i}. {stage}" for i, stage in enumerate(report["current_workflow"], 1))
    add("")
    add("## Likely cost leaks")
    lines.extend(f"- {leak}" for leak in report["likely_cost_leaks"])
    add("")
    add("## Cost model (base scenario), with rationale")
    add(f"- Current handling: {inp.manual_minutes_per_unit:g} min / 60 x "
        f"{money(inp.wage_per_hour, cur)}/hour = {money(m['current_handling_per_unit'], cur)} per {inp.unit}.")
    add(f"- Current failure cost: {inp.failure_rate:.0%} x {money(inp.cost_per_failure, cur)} "
        f"= {money(m['current_failure_per_unit'], cur)} per {inp.unit}.")
    add(f"- Current total: {money(m['current_total_per_unit'], cur)} per {inp.unit}, "
        f"{money(m['current_monthly_cost'], cur)} per month.")
    add(f"- Optimized handling: {inp.target_minutes_per_unit:g} min / 60 x "
        f"{money(inp.wage_per_hour, cur)}/hour = {money(m['optimized_handling_per_unit'], cur)} per {inp.unit}.")
    add(f"- Optimized failure cost: {inp.failure_rate:.0%} x (1 - {inp.failure_reduction:.0%}) x "
        f"{money(inp.cost_per_failure, cur)} = {money(m['optimized_failure_per_unit'], cur)} per {inp.unit}.")
    add(f"- Optimized total: {money(m['optimized_total_per_unit'], cur)} per {inp.unit}, "
        f"{money(m['optimized_monthly_cost'], cur)} per month.")
    add(f"- Gross saving: {money(m['gross_saving_per_unit'], cur)} per {inp.unit}. "
        f"Conservative saving after {inp.haircut:.0%} haircut: "
        f"{money(m['conservative_saving_per_unit'], cur)} per {inp.unit}, "
        f"{money(m['conservative_monthly_saving'], cur)} per month.")
    add("")
    add("### Low / base / high stress scenarios (all drivers move together; conservative monthly saving, haircut applied)")
    for label in ("low", "base", "high"):
        s = m["sensitivity"][label]
        add(f"- {label}: {money(s['conservative_monthly_saving'], cur)} per month "
            f"at {s['units_per_month']:,.0f} {inp.unit}s.")
    add("")
    add("## Assumptions")
    lines.extend(f"- {a}" for a in report["assumptions"])
    add("")
    add("## Optimized workflow")
    lines.extend(f"- {step}" for step in report["optimized_workflow"])
    add("")
    add("## Qualification questions before quoting this as real")
    lines.extend(f"- {q}" for q in report["qualification_questions"])
    add("")
    add("## 14-day pilot plan")
    lines.extend(f"- {step}" for step in report["pilot_plan"])
    add("")
    add("## Guardrails")
    lines.extend(f"- {g}" for g in report["guardrails"])
    add("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Optional model narrative (never touches the maths)
#
# Provider order (COST_OPS_MODEL_PROVIDER=auto, the default):
#   1. Google Gemini via the connected Sprites connector gateway
#      (SPRITES_GEMINI_GATEWAY, default documented below; no key in code).
#   2. DeepSeek / OpenAI-compatible Custom API via a Sprites connector.
#      The key lives in the connector, outside the Sprite. This code only
#      needs the gateway base URL: from COST_OPS_CONNECTOR_GATEWAY_BASE_URL
#      if the operator set it, otherwise discovered inside the Sprite with
#      the documented `sprite-env connectors find <query> --json`
#      (https://docs.fly.io/sprites/sprites-2/connectors). Calls go to
#      <gateway_base_url>/chat/completions with NO Authorization header;
#      the gateway authenticates the Sprite and attaches the credential.
#   3. Gemini direct, if GEMINI_API_KEY is set in the environment.
#   4. A deterministic, evidence-cited summary written by this file, so the
#      demo always works and never invents a figure.
# COST_OPS_MODEL_PROVIDER=sprites-gemini|deepseek|gemini|none forces one route.
# ---------------------------------------------------------------------------

_CONNECTOR_GATEWAY_HOSTS = ("sprite.internal", "api.sprites.dev")
_discovery_cache: dict[str, Any] = {}

# In-memory quota cache: a successful identified research result and a
# successful honest model narrative are reused for 6 hours, so repeat
# demo runs for the same brand make no Gemini call at all. Failures and
# unidentified research are never cached (a retry may succeed / ground).
# COST_OPS_CACHE_TTL_SECONDS=0 disables. Per-process only; a restart
# clears it. Deep copies in/out so callers cannot mutate cached data.
_CACHE_LOCK = threading.Lock()
_research_cache: dict[str, tuple[float, float, dict[str, Any]]] = {}
_narrative_cache: dict[str, tuple[float, float, dict[str, Any]]] = {}
_sprite_internal_cache: dict[str, bool] = {}


def _cache_ttl_seconds() -> float:
    try:
        return float(os.environ.get(
            "COST_OPS_CACHE_TTL_SECONDS", "21600") or 21600)
    except ValueError:
        return 21600.0


def _clear_caches() -> None:
    with _CACHE_LOCK:
        _research_cache.clear()
        _narrative_cache.clear()
        _sprite_internal_cache.clear()


def _cache_get(cache: dict, key: str) -> dict[str, Any] | None:
    ttl = _cache_ttl_seconds()
    if ttl <= 0:
        return None
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = cache.get(key)
        if not entry:
            return None
        expires, stored, value = entry
        if now >= expires:
            cache.pop(key, None)
            return None
        hit = copy.deepcopy(value)
    hit["cached"] = True
    hit["cache_age_seconds"] = round(now - stored, 1)
    hit["cache_ttl_seconds"] = ttl
    return hit


def _cache_put(cache: dict, key: str, value: dict[str, Any]) -> None:
    ttl = _cache_ttl_seconds()
    if ttl <= 0:
        return
    now = time.monotonic()
    stored = copy.deepcopy(value)
    stored.pop("cached", None)
    stored.pop("cache_age_seconds", None)
    stored.pop("cache_ttl_seconds", None)
    with _CACHE_LOCK:
        # Bound memory: drop expired, then oldest if still large.
        for k in [k for k, v in cache.items() if now >= v[0]]:
            cache.pop(k, None)
        while len(cache) >= 128:
            cache.pop(min(cache, key=lambda k: cache[k][1]), None)
        cache[key] = (now + ttl, now, stored)


def _norm_key_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def _research_cache_key(brand: str, website: str, notes: str) -> str:
    return json.dumps([
        _norm_key_text(brand),
        _norm_key_text(website).rstrip("/"),
        _norm_key_text(notes),
        os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        os.environ.get("COST_OPS_MODEL_PROVIDER", "auto").strip().lower(),
    ], ensure_ascii=False)


def _sprite_internal_resolvable() -> bool:
    """Can sprite.internal resolve here? Env-detected, cached per process.

    A Fly Machine (FLY_APP_NAME/FLY_MACHINE_ID set) is not a Sprite, so
    sprite.internal cannot resolve there; probing it only burns time and
    produces gaierror noise. COST_OPS_SPRITE_INTERNAL=reachable|
    unreachable overrides detection (operator/test use).
    """
    override = os.environ.get(
        "COST_OPS_SPRITE_INTERNAL", "").strip().lower()
    if override in ("reachable", "yes", "true", "1"):
        return True
    if override in ("unreachable", "no", "false", "0"):
        return False
    if os.environ.get("FLY_APP_NAME") or os.environ.get("FLY_MACHINE_ID"):
        return False
    with _CACHE_LOCK:
        if "resolvable" in _sprite_internal_cache:
            return _sprite_internal_cache["resolvable"]
    try:
        socket.getaddrinfo("sprite.internal", 80, type=socket.SOCK_STREAM)
        resolvable = True
    except OSError:
        resolvable = False
    with _CACHE_LOCK:
        _sprite_internal_cache["resolvable"] = resolvable
    return resolvable


def _skip_connector_route(choice: str) -> bool:
    """Skip the Sprites connector when it cannot work and direct can.

    Only in auto mode, only when a direct Gemini key is configured, and
    only when the gateway host is sprite.internal and that name does not
    resolve in this environment (public Fly Machine). Inside a Sprite
    (resolvable, usually no direct key) the connector is still used.
    An explicit sprites-gemini choice is never skipped.
    """
    if choice != "auto":
        return False
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        return False
    gateway = os.environ.get(
        "SPRITES_GEMINI_GATEWAY", DEFAULT_SPRITES_GEMINI_GATEWAY)
    if urlparse(gateway).hostname != "sprite.internal":
        return False
    return not _sprite_internal_resolvable()



def _valid_gateway_url(url: str, *, operator_supplied: bool) -> bool:
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if operator_supplied:
        return True  # operator explicitly configured this base URL
    # Discovered URLs must be the documented Sprites gateway hosts.
    return parsed.hostname in _CONNECTOR_GATEWAY_HOSTS


def _gateway_from_find_result(data: Any) -> str | None:
    """Extract gateway_base_url from a `connectors find --json` result."""
    if not isinstance(data, dict):
        return None
    entries = []
    if isinstance(data.get("connector"), dict):
        entries.append((data.get("match"), data["connector"]))
    for cand in data.get("candidates") or []:
        if isinstance(cand, dict) and isinstance(cand.get("connector"), dict):
            entries.append((cand.get("match"), cand["connector"]))
    for match, conn in entries:
        url = str(conn.get("gateway_base_url") or "").strip().rstrip("/")
        if match == "connected" and url and _valid_gateway_url(
                url, operator_supplied=False):
            return url
    return None


def discover_connector_gateway(runner=None) -> str | None:
    """Find a connected DeepSeek/Custom API connector gateway, or None.

    Env override first (no key involved, just a URL), then the documented
    in-Sprite discovery command. Result is cached for the process; set
    COST_OPS_CONNECTOR_DISCOVERY=off to skip the subprocess entirely.
    """
    env_url = os.environ.get(
        "COST_OPS_CONNECTOR_GATEWAY_BASE_URL", "").strip().rstrip("/")
    if env_url:
        return env_url if _valid_gateway_url(
            env_url, operator_supplied=True) else None
    if os.environ.get("COST_OPS_CONNECTOR_DISCOVERY", "").strip().lower() \
            in ("off", "0", "false", "no"):
        return None
    if "gateway" in _discovery_cache:
        return _discovery_cache["gateway"]
    queries = [q.strip() for q in os.environ.get(
        "COST_OPS_CONNECTOR_QUERIES",
        "deepseek,api.deepseek.com,custom_api").split(",") if q.strip()]
    binary = shutil.which("sprite-env") or (
        "/.sprite/bin/sprite-env"
        if os.path.exists("/.sprite/bin/sprite-env") else None)
    gateway = None
    if binary:
        run = runner or (lambda cmd: subprocess.run(
            cmd, capture_output=True, text=True, timeout=15))
        for query in queries:
            try:
                proc = run([binary, "connectors", "find", query, "--json"])
                gateway = _gateway_from_find_result(
                    json.loads(proc.stdout or "{}"))
            except Exception:
                gateway = None
            if gateway:
                break
    _discovery_cache["gateway"] = gateway
    return gateway


def _evidence_index(report: dict[str, Any]) -> list[dict[str, str]]:
    """Numbered citations [E1]... the narrative is required to use."""
    return [{"id": f"E{i + 1}", "source": e.get("source", ""),
             "snippet": e.get("snippet", "")}
            for i, e in enumerate(report.get("evidence") or [])]


def narrative_prompt(report: dict[str, Any]) -> str:
    citations = _evidence_index(report)
    payload = {
        "brand": report.get("brand"),
        "website": report.get("website"),
        "status": report.get("status"),
        "plain_verdict": report.get("plain_verdict"),
        "site_classification": report.get("site_classification"),
        "pages_checked": report.get("pages_checked"),
        "evidence_citations": citations,
        "evidence_signals": report.get("evidence_signals"),
        "competitors": report.get("competitors"),
        "workflow_inference": report.get("workflow_inference"),
        "likely_cost_leaks": report.get("likely_cost_leaks"),
        "assumptions": report.get("assumptions"),
        "estimates": report.get("estimates"),
        "outside_in_signals": report.get("outside_in_signals"),
        "revenue_sanity": report.get("revenue_sanity"),
        "volume_sanity": report.get("volume_sanity"),
        "competitor_compare": report.get("competitor_compare"),
        "research": {k: (report.get("research") or {}).get(k)
                     for k in ("mode", "summary", "sources", "note")},
        # Cache-age gap excluded: it changes every warm run and must
        # not bust the narrative cache it describes.
        "evidence_gaps": [g for g in report.get("evidence_gaps") or []
                          if not str(g).startswith(
                              "Research served from the in-memory cache")],
        "qualification_questions": report.get("qualification_questions"),
        "cost_model": report.get("cost_model"),
    }
    rules = [
        "You are an operations specialist writing a Level 0 teardown.",
        "Under 200 words, plain English.",
        "Cite sourced evidence with its citation id, like [E1], for every "
        "claim about what the business does. A claim with no citation id "
        "must be labelled inference or assumption.",
        "Never invent numbers or add competitors beyond those listed; "
        "listed competitors are context only, keep their label (likely/"
        "UNVERIFIED where shown), and never derive savings from them. "
        "Use only figures present "
        "in cost_model and estimates, call them independently estimated "
        "low/base/high ranges with a 50% haircut, not company data, and "
        "say if research was unverified.",
        "Separate evidence from inference and assumptions explicitly.",
        "Format with markdown: each section heading on its own line "
        "(### Evidence, ### Inference and Assumptions, ### Where Money "
        "Leaks, ### What to Fix First, ### What to Verify Before Quoting "
        "Savings), each bullet on its own line starting with '- ', bold "
        "only short labels. No raw HTML.",
    ]
    if not report.get("cost_model"):
        rules.append(
            "cost_model is null: NO cost model was built. Say so plainly, "
            "explain why from the classification and evidence gaps, state "
            "what evidence would change that, and do not quote any "
            "cost, saving, price, or per-unit figure of any kind.")
    else:
        rules.append(
            "Explain where money leaks, what to fix first, and what must "
            "be verified before quoting the conservative saving.")
    return "\n".join(rules) + "\n\nReport JSON:\n" + json.dumps(payload)


_MONEY_CLAIM = re.compile(
    r"(₦|\$|£|€|\bNGN\b|\bUSD\b)\s?[\d,]+|"
    r"[\d,]+(\.\d+)?\s*(per\s+(order|unit|booking|applicant|enquiry|ticket|article|campaign|transaction|visit|application)"
    r"|/ ?(order|unit|month|day))|"
    r"\bsav(e|es|ing|ings)\b[^.]{0,40}[\d,]", re.I)


def narrative_is_honest(text: str, report: dict[str, Any]) -> bool:
    """Reject model text that invents costs or skips evidence citations."""
    if not text or len(text.strip()) < 40:
        return False
    if not report.get("cost_model") and _MONEY_CLAIM.search(text):
        return False
    if report.get("evidence") and not re.search(r"\[E\d+\]", text):
        return False
    return True


def deterministic_narrative(report: dict[str, Any]) -> str:
    """Evidence-cited summary with no model. Always available, never invents."""
    citations = _evidence_index(report)
    cited = " ".join(
        f"[{c['id']}] {c['snippet']} (source: {c['source']})"
        for c in citations[:3])
    if not report.get("cost_model"):
        gaps = "; ".join(report.get("evidence_gaps") or []) or \
            "evidence is insufficient"
        return (
            f"No cost model. {report.get('refusal_reason', '')} "
            + (f"Evidence seen: {cited} " if cited else
               "No sourced evidence snippets were found. ")
            + f"Gaps: {gaps}. The agent estimates cost drivers itself, "
              "but only for an evidenced operational business; inventing "
              "one here would invent the saving.")
    m = report["cost_model"]
    inp = report.get("inputs") or {}
    cur = inp.get("currency", "NGN")
    unit = inp.get("unit", "unit")
    return (
        (f"Evidence: {cited} " if cited else
         "Classification rests on supplied notes; no public pages checked. ")
        + f"Inference: the likely leaks are "
          f"{'; '.join((report.get('likely_cost_leaks') or [])[:2])}. "
        + f"Model (independently estimated ranges, not company data): current "
          f"{money(m['current_total_per_unit'], cur)} per {unit}, target "
          f"{money(m['optimized_total_per_unit'], cur)}, conservative saving "
          f"after haircut {money(m['conservative_saving_per_unit'], cur)} "
          f"per {unit}. Low/high scenarios and estimate rationale are "
          "in the report. Verify volume, channel split and failure cost "
          "with the team before quoting it.")


_post_state = threading.local()


def _failure(kind: str, *, status: int | None = None,
             retryable: bool = False, attempts: int = 1,
             detail: str = "") -> dict[str, Any]:
    """Safe failure record: status/class only, never body or credential."""
    return {
        "kind": kind,
        "status": status,
        "status_class": (f"{status // 100}xx" if status else "unknown"),
        "retryable": retryable,
        "attempts": attempts,
        "detail": detail or kind.replace("_", " "),
    }


def _last_post_failure() -> dict[str, Any] | None:
    return getattr(_post_state, "failure", None)


def _retry_backoff(attempt: int, retry_after: str | None = None) -> float:
    try:
        base = float(os.environ.get(
            "COST_OPS_RETRY_BACKOFF_SECONDS", "0.75"))
    except ValueError:
        base = 0.75
    delay = max(0.0, base) * (2 ** (attempt - 1))
    if retry_after:
        try:
            delay = max(delay, min(float(retry_after), 5.0))
        except ValueError:
            pass
    return min(delay, 5.0)


def _post_json(url: str, payload: dict[str, Any],
               headers: dict[str, str]) -> dict[str, Any] | None:
    """POST JSON with retry on transient 429 / 5xx / timeout only.

    Up to 3 attempts with exponential backoff (Retry-After honoured,
    capped). The last failure is recorded thread-locally as status and
    status class only: response bodies, headers and credentials are
    never logged or returned, so a 429 quota body cannot leak anything.
    """
    _post_state.failure = None
    host = urlparse(url).hostname or "unknown-host"
    for attempt in range(1, 4):
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **headers},
            method="POST")
        retry_after = None
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                data = json.loads(response.read().decode("utf-8"))
            _post_state.failure = None
            return data
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            retryable = status == 429 or 500 <= status < 600
            retry_after = exc.headers.get("Retry-After") \
                if exc.headers else None
            failure = _failure(
                "rate_limited" if status == 429 else "http",
                status=status, retryable=retryable, attempts=attempt,
                detail=(f"HTTP {status} rate limited" if status == 429
                        else f"HTTP {status}"))
            try:
                exc.close()
            except Exception:
                pass
        except (TimeoutError, socket.timeout):
            retryable = True
            failure = _failure("timeout", retryable=True,
                               attempts=attempt,
                               detail="request timed out")
        except urllib.error.URLError as exc:
            reason = exc.reason
            timed_out = isinstance(reason, (TimeoutError, socket.timeout)) \
                or "timed out" in str(reason).lower()
            retryable = timed_out
            failure = _failure(
                "timeout" if timed_out else "network",
                retryable=retryable, attempts=attempt,
                detail=("request timed out" if timed_out else
                        f"network error ({type(reason).__name__})"))
        except Exception as exc:  # invalid JSON, TLS, reset: not retried
            retryable = False
            failure = _failure(
                "invalid_response" if isinstance(
                    exc, (json.JSONDecodeError, UnicodeDecodeError))
                else "network",
                retryable=False, attempts=attempt,
                detail=f"request failed ({type(exc).__name__})")
        _post_state.failure = failure
        will_retry = retryable and attempt < 3
        print(f"[model] POST {host} failed: {failure['detail']} "
              f"class={failure['status_class']} attempt={attempt}/3"
              + (" retrying" if will_retry else ""),
              file=sys.stderr)
        if not will_retry:
            return None
        delay = _retry_backoff(attempt, retry_after)
        if delay:
            time.sleep(delay)
    return None


def deepseek_connector_narrative(report: dict[str, Any],
                                 gateway: str | None = None) -> str | None:
    """DeepSeek via Sprites connector gateway. No key, no Authorization."""
    gateway = gateway if gateway is not None else discover_connector_gateway()
    if not gateway:
        return None
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip() \
        or "deepseek-chat"
    data = _post_json(
        gateway.rstrip("/") + "/chat/completions",
        {"model": model, "temperature": 0.2,
         "messages": [{"role": "user",
                       "content": narrative_prompt(report)}]},
        headers={})  # gateway attaches the stored credential
    try:
        return data["choices"][0]["message"]["content"].strip() or None
    except (TypeError, KeyError, IndexError, AttributeError):
        return None


DEFAULT_SPRITES_GEMINI_GATEWAY = (
    "http://sprite.internal/v1/gateway/gemini/Am57Fr8X0f48ZWLPYBy6Dg")


def sprites_gemini_narrative(report: dict[str, Any]) -> str | None:
    """Gemini via Sprites connector; credential stays outside Sprite."""
    gateway = os.environ.get(
        "SPRITES_GEMINI_GATEWAY", DEFAULT_SPRITES_GEMINI_GATEWAY
    ).strip().rstrip("/")
    if not gateway or not _valid_gateway_url(gateway, operator_supplied=True):
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() \
        or "gemini-3.5-flash-lite"
    data = _post_json(
        f"{gateway}/v1beta/models/{model}:generateContent",
        {"contents": [{"parts": [{"text": narrative_prompt(report)}]}]},
        headers={})  # gateway attaches connector credential
    try:
        parts = data["candidates"][0]["content"]["parts"]
        return "".join(str(x.get("text", "")) for x in parts).strip() or None
    except (TypeError, KeyError, IndexError, AttributeError):
        return None


def gemini_narrative(report: dict[str, Any]) -> str | None:
    """Gemini fallback. Key only from GEMINI_API_KEY env, never in code."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    data = _post_json(
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent",
        {"contents": [{"parts": [{"text": narrative_prompt(report)}]}]},
        headers={"x-goog-api-key": api_key})
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"].strip() \
            or None
    except (TypeError, KeyError, IndexError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# Independent Gemini research (name-first)
#
# The user should not have to know volume/minutes/wage. Gemini researches
# the business by name through the Sprites connector, or directly via
# GEMINI_API_KEY on the public Machine where no connector exists:
# knowledge-only first (labelled knowledge_unverified), google_search
# grounding only if knowledge cannot identify the business. Research identifies
# the business, finds its website, summarises public evidence and proposes
# driver estimate ranges. Code validates/clamps every range and does all
# maths; research numbers are estimates, never company data.
# ---------------------------------------------------------------------------

def _gemini_gateway() -> str:
    return os.environ.get(
        "SPRITES_GEMINI_GATEWAY", DEFAULT_SPRITES_GEMINI_GATEWAY
    ).strip().rstrip("/")


def _gemini_generate_result(
        prompt: str, *, grounded: bool, direct: bool = False,
        ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """One Gemini call plus its safe failure record (status/class only).

    Connector route (inside a Sprite): gateway attaches the stored
    credential, no header is sent. Direct route (public Machine, where
    sprite.internal does not resolve): GEMINI_API_KEY from the
    environment only, sent as x-goog-api-key, never logged or returned.
    Transient 429/5xx/timeout retries live in _post_json (3 attempts).
    """
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() \
        or "gemini-3.5-flash-lite"
    payload: dict[str, Any] = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2}}
    if grounded:
        payload["tools"] = [{"google_search": {}}]
    if direct:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            return None, _failure(
                "not_configured", detail="direct Gemini key not configured")
        data = _post_json(
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent",
            payload, headers={"x-goog-api-key": api_key})
    else:
        gateway = _gemini_gateway()
        if not gateway or not _valid_gateway_url(
                gateway, operator_supplied=True):
            return None, _failure(
                "not_configured",
                detail="Sprites Gemini connector gateway not configured")
        data = _post_json(
            f"{gateway}/v1beta/models/{model}:generateContent",
            payload, headers={})  # gateway attaches connector credential
    if data is not None:
        return data, None
    # _post_json records the real failure; a mocked/empty None with no
    # record is an unknown no-response, not retried further here.
    return None, _last_post_failure() or _failure(
        "no_response", detail="no response from research route")


def _gemini_generate(prompt: str, *, grounded: bool,
                     direct: bool = False) -> dict[str, Any] | None:
    return _gemini_generate_result(
        prompt, grounded=grounded, direct=direct)[0]


def _gemini_text_and_sources(data: dict[str, Any] | None,
                             ) -> tuple[str, list[dict[str, str]]]:
    try:
        candidate = data["candidates"][0]
        text = "".join(str(part.get("text", ""))
                       for part in candidate["content"]["parts"]).strip()
    except (TypeError, KeyError, IndexError, AttributeError):
        return "", []
    sources: list[dict[str, str]] = []
    metadata = candidate.get("groundingMetadata") or {}
    for chunk in metadata.get("groundingChunks") or []:
        web = (chunk or {}).get("web") or {}
        if web.get("uri"):
            sources.append({"url": str(web["uri"]),
                            "title": str(web.get("title") or web["uri"])})
    return text, sources


def research_prompt(brand: str, website: str = "", notes: str = "") -> str:
    return (
        "Research this business for an outside-in operations cost "
        "teardown. Return ONLY a JSON object, no markdown fences, with "
        "keys: identified (bool: you can identify a real business by "
        "this name), operational (bool: repeatable units like orders, "
        "articles, transactions, patient visits or applications; a "
        "digital media publisher IS operational, unit article or ad "
        "campaign), workflow_type (one of logistics, recruitment, salon, "
        "ecommerce, food, media, fintech, health, education, generic "
        "operations, personal portfolio, content / blog), unit (the "
        "repeatable unit for THIS business only, e.g. order, article, "
        "ad campaign, transaction, patient visit, student application, "
        "booking), website (official URL or "
        "empty string), summary (2-3 sentences: what it does, where, "
        "channels, scale), evidence (list of {snippet, source} public "
        "facts), competitors (REQUIRED list of 2-5 {name, basis, source, "
        "website (official URL or empty, never invented)} "
        "for an identified operational business whose market you know. "
        "Each competitor must match on ALL of: similar scale (same "
        "league: locations, volume, staff or audience size within "
        "roughly an order of magnitude), same geography/areas served, "
        "and same customer and job-to-be-done. Basis MUST state the "
        "scale match and the area match explicitly, e.g. 'similar "
        "multi-city scale, both deliver food in Lagos and Abuja for "
        "the same app-ordering customers'. Exclude global giants and "
        "tiny local players unless they directly take the same "
        "customers in the same areas; if included, basis must say why "
        "they are direct despite the size gap. Source = URL/title if "
        "grounded else 'model knowledge'. Do NOT leave it empty just "
        "because the business's own website does not name rivals; e.g. "
        "a Nigerian food-delivery platform's competitors are other "
        "food-delivery platforms of comparable scale in the same "
        "Nigerian cities. Leave empty only if unidentified, "
        "non-operational, or you genuinely do not know the market), "
        "scale_signals (list of {signal, value, source}: locations, "
        "cities, staff, riders, app downloads, followers, customers, "
        "orders per day if stated; only numbers you actually found or "
        "label source 'model knowledge'), "
        "pricing ({revenue_per_unit_range:[low,base,high] = company "
        "revenue per unit from fees/commission/take rate, NOT basket "
        "value, basket_range:[low,base,high], take_rate_percent_range:"
        "[low,base,high], visible_prices:[{item,amount,source}], basis, "
        "source}; leave ranges empty rather than invent), "
        "headcount_signals ({employees_range:[low,base,high], "
        "open_roles:[{title,count,source}], support_ops_hiring (bool), "
        "salary_signals:[{signal,source}], basis, source}), "
        "process_observation ({support_channels:[], visible_steps:[], "
        "refund_policy, response_time_signal, source}), "
        "review_signals ({rating_out_of_5, review_count, "
        "complaint_themes:[], failure_signal, source}), "
        "estimates (object "
        "with volume_per_day, manual_minutes_per_unit, "
        "target_minutes_per_unit, wage_per_hour, failure_rate (0 to 1), "
        "cost_per_failure; each {range:[low,base,high], rationale}). "
        "Wage and cost_per_failure in NGN unless evidence says otherwise. "
        "Estimates must be honest wide ranges for a Nigerian operator of "
        "this type and scale, with rationale citing the scale evidence. "
        "workflow_type, unit and estimates must all describe the same "
        "business type; never use salon/booking drivers for a media, "
        "fintech, health or education business, or vice versa. "
        "If this is a personal portfolio, blog, or you cannot identify "
        "an operational business, set identified/operational honestly "
        "and leave estimates empty. Never invent a website URL.\n"
        f"Business name: {brand}\nWebsite supplied: {website or '(none)'}\n"
        f"Notes: {notes or '(none)'}")


def _normalize_competitors(raw: Any) -> list[dict[str, str]]:
    """Competitor dicts {name, basis, source}; strings accepted."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw or []:
        if isinstance(item, dict) and item.get("name"):
            name = str(item["name"]).strip()[:60]
            basis = str(item.get("basis") or item.get("why") or
                        "").strip()[:240]
            source = str(item.get("source") or "").strip()[:240]
            website_c = str(item.get("website") or "").strip()[:240]
        elif isinstance(item, str) and item.strip():
            name, basis, source, website_c = item.strip()[:60], "", "", ""
        else:
            continue
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append({"name": name, "basis": basis, "source": source,
                        **({"website": website_c} if website_c.startswith(
                            ("http://", "https://")) else {})})
    return out[:8]


def _parse_research(text: str, sources: list[dict[str, str]],
                    grounded: bool,
                    provider: str = "sprites-gemini-connector",
                    ) -> dict[str, Any] | None:
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(),
                     flags=re.M).strip()
    match = re.search(r"\{.*\}", cleaned, flags=re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    mode = "grounded" if grounded and sources else "knowledge_unverified"
    return {
        "mode": mode,
        "provider": provider,
        "identified": bool(data.get("identified")),
        "operational": bool(data.get("operational")),
        "workflow_type": _normalize_workflow(data.get("workflow_type")),
        "unit": _clean_unit(data.get("unit")),
        "website": str(data.get("website") or "").strip(),
        "summary": str(data.get("summary") or "")[:1200],
        "evidence": data.get("evidence") or [],
        "competitors": _normalize_competitors(data.get("competitors")),
        "scale_signals": data.get("scale_signals") or [],
        "pricing": data.get("pricing") if isinstance(
            data.get("pricing"), dict) else {},
        "headcount_signals": data.get("headcount_signals") if isinstance(
            data.get("headcount_signals"), dict) else {},
        "process_observation": data.get("process_observation") if isinstance(
            data.get("process_observation"), dict) else {},
        "review_signals": data.get("review_signals") if isinstance(
            data.get("review_signals"), dict) else {},
        "estimates": data.get("estimates") or {},
        "sources": sources,
        "note": ("Grounded in web sources returned by Gemini Google "
                 "Search grounding." if mode == "grounded" else
                 "Gemini model knowledge, UNVERIFIED by web sources."),
    }


def _research_failure_record(failures: list[dict[str, Any]],
                             note: str = "") -> dict[str, Any]:
    record = {
        "mode": "none", "provider": None, "unavailable": True,
        "identified": None, "operational": None, "workflow_type": "",
        "unit": "", "website": "", "summary": "", "evidence": [],
        "competitors": [], "scale_signals": [], "pricing": {},
        "headcount_signals": {}, "process_observation": {},
        "review_signals": {}, "estimates": {}, "sources": [],
        "failures": failures,
    }
    summary = _research_failure_summary(record)
    record["note"] = note or (
        "Research unavailable"
        + (f": {summary}" if summary else "")
        + ". Please retry in a minute, or add the official website/"
          "notes. This failure says nothing about whether the "
          "business is operational.")
    print(f"[research] unavailable: {summary or record['note']}",
          file=sys.stderr)
    return record


def gemini_research(brand: str, website: str = "",
                    notes: str = "") -> dict[str, Any]:
    """Research by name: knowledge first, grounded only if needed.

    Quota order: a knowledge-only call first (no google_search tool,
    the call that was 429ing on grounding quota). If it identifies the
    business, that result is used and labelled knowledge_unverified /
    UNVERIFIED everywhere; no grounded call is spent. Grounded search
    is tried only when knowledge cannot identify the business (or the
    knowledge call fails), and a grounded answer with web sources is
    labelled grounded; without sources it stays UNVERIFIED.
    Routes, as available: direct Gemini API first when GEMINI_API_KEY
    is configured, then the Sprites connector gateway, except the
    connector is skipped entirely in auto mode when a direct key is
    configured and sprite.internal does not resolve in this
    environment (public Fly Machine). Successful identified research
    is cached in memory for 6 hours per brand/website/notes, so a
    repeat run makes no Gemini call. Transient 429/5xx/timeout
    failures retry up to 3 attempts with backoff inside _post_json.
    If every route fails, returns a mode=none record with
    unavailable=True and safe failure details (provider,
    grounded/knowledge, HTTP status and class, attempts; never a
    body or credential) instead of None, so callers can say
    "research unavailable, retry" rather than mislabelling a
    quota/timeout failure as insufficient evidence.
    """
    if os.environ.get("COST_OPS_RESEARCH", "").strip().lower() in (
            "off", "0", "false", "no"):
        return _research_failure_record(
            [_failure("disabled", detail="research disabled by operator")],
            note="Research is disabled by operator configuration; "
                 "classification rests on supplied website/notes only.")
    choice = os.environ.get(
        "COST_OPS_MODEL_PROVIDER", "auto").strip().lower() or "auto"
    if choice == "none":
        return _research_failure_record(
            [_failure("disabled", detail="model provider set to none")],
            note="Research is disabled by operator configuration; "
                 "classification rests on supplied website/notes only.")
    cache_key = _research_cache_key(brand, website, notes)
    cached = _cache_get(_research_cache, cache_key)
    if cached is not None:
        return cached
    transports: list[tuple[str, bool]] = []
    if choice in ("auto", "gemini") and \
            os.environ.get("GEMINI_API_KEY", "").strip():
        transports.append(("gemini-direct", True))
    if choice in ("auto", "sprites-gemini", "sprites_gemini", "connector") \
            and not _skip_connector_route(choice):
        transports.append(("sprites-gemini-connector", False))
    if choice == "gemini" and not transports:
        transports.append(("gemini-direct", True))  # records not_configured
    if not transports:
        # e.g. DeepSeek-only preference: no Gemini research route.
        transports.append(("sprites-gemini-connector", False))
    prompt = research_prompt(brand, website, notes)
    failures: list[dict[str, Any]] = []
    ungrounded_candidate: dict[str, Any] | None = None
    unidentified_candidate: dict[str, Any] | None = None
    for grounded in (False, True):
        for provider, direct in transports:
            data, failure = _gemini_generate_result(
                prompt, grounded=grounded, direct=direct)
            text, sources = _gemini_text_and_sources(data)
            if not text:
                failures.append({
                    **(failure or _failure(
                        "empty_response",
                        detail="research route returned no text")),
                    "provider": provider,
                    "research_mode": "grounded" if grounded else "knowledge"})
                continue
            parsed = _parse_research(
                text, sources if grounded else [],
                grounded=grounded, provider=provider)
            if not parsed:
                failures.append({
                    **_failure("invalid_response",
                               detail="research response was not "
                                      "parseable JSON"),
                    "provider": provider,
                    "research_mode": "grounded" if grounded else "knowledge"})
                continue
            if not grounded and parsed.get("identified"):
                # Knowledge identified it: use it, labelled UNVERIFIED,
                # and spend no grounded call.
                if failures:
                    parsed["failures"] = failures
                _cache_put(_research_cache, cache_key, parsed)
                return parsed
            if grounded and parsed.get("identified"):
                if failures:
                    parsed["failures"] = failures
                _cache_put(_research_cache, cache_key, parsed)
                return parsed
            if grounded and parsed["mode"] == "grounded":
                # Grounded sources but still unidentified: honest
                # refusal material; do not spend more calls. Not
                # cached, so a later retry can re-check.
                if failures:
                    parsed["failures"] = failures
                return parsed
            # Unidentified (or grounded answer without web sources):
            # keep as candidate and give the next route / grounded
            # pass its chance to identify the business.
            if grounded:
                ungrounded_candidate = ungrounded_candidate or parsed
            else:
                unidentified_candidate = \
                    unidentified_candidate or parsed
        if ungrounded_candidate:
            if failures:
                ungrounded_candidate["failures"] = failures
            return ungrounded_candidate
    if unidentified_candidate is not None:
        # Every grounded route failed too; the knowledge answer that
        # could not identify the business is still the honest result,
        # with the grounded failures attached. Not cached.
        if failures:
            unidentified_candidate["failures"] = failures
        return unidentified_candidate
    return _research_failure_record(failures)


def _narrative_cache_key(report: dict[str, Any], choice: str) -> str:
    """Fingerprint of everything the narrative may cite or quote.

    Keyed by brand plus the report facts, so the same brand with
    different overrides/evidence never reuses a stale narrative.
    """
    payload = {
        "brand": _norm_key_text(str(report.get("brand") or "")),
        "choice": choice,
        "model": os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        "website": report.get("website"),
        "status": report.get("status"),
        "workflow_type": report.get("workflow_type"),
        "inputs": report.get("inputs"),
        "cost_model": report.get("cost_model"),
        "estimates": report.get("estimates"),
        "evidence": report.get("evidence"),
        "competitors": report.get("competitors"),
        "research_mode": (report.get("research") or {}).get("mode"),
        "research_summary": (report.get("research") or {}).get("summary"),
        # Cache-age gap excluded: it changes every warm run and must
        # not bust the narrative cache it describes.
        "evidence_gaps": [g for g in report.get("evidence_gaps") or []
                          if not str(g).startswith(
                              "Research served from the in-memory cache")],
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, default=str).encode()).hexdigest()


def model_narrative(report: dict[str, Any]) -> dict[str, Any]:
    """Best available honest narrative, with provider and citations named.

    Model output that invents costs (null model) or ignores the evidence
    citations is rejected, not shown; the deterministic summary stands in.
    A successful honest model narrative is cached in memory for 6 hours
    (same brand + same report facts), so a repeat demo run makes no
    narrative call. The narrative cannot reuse the research call: it
    must cite fetched evidence and quote the finished deterministic
    maths, neither of which exists when research runs, so it stays a
    second call on a cold cache and zero calls on a warm one.
    """
    choice = os.environ.get(
        "COST_OPS_MODEL_PROVIDER", "auto").strip().lower() or "auto"
    cache_key = _narrative_cache_key(report, choice)
    if choice != "none":
        cached = _cache_get(_narrative_cache, cache_key)
        if cached is not None:
            return cached
    routes: list[tuple[str, Any]] = []
    if choice in ("auto", "sprites-gemini", "sprites_gemini", "connector") \
            and not _skip_connector_route(choice):
        routes.append(("sprites-gemini-connector", sprites_gemini_narrative))
    if choice in ("auto", "deepseek", "custom", "custom_api"):
        routes.append(("deepseek-connector", deepseek_connector_narrative))
    if choice in ("auto", "gemini"):
        routes.append(("gemini", gemini_narrative))
    rejected = []
    for provider, fn in routes:
        try:
            text = fn(report)
        except Exception:
            text = None
        if text and narrative_is_honest(text, report):
            result = {"provider": provider, "text": text,
                      "citations": _evidence_index(report),
                      "rejected_providers": rejected, "cached": False}
            _cache_put(_narrative_cache, cache_key, result)
            return result
        if text:
            rejected.append(provider)
    return {"provider": "deterministic (no model connector/key available"
                        + ("; model output rejected as dishonest"
                           if rejected else "") + ")",
            "text": deterministic_narrative(report),
            "citations": _evidence_index(report),
            "rejected_providers": rejected}


def provider_status() -> dict[str, Any]:
    """What narrative route would be used. Never exposes any credential."""
    gateway = discover_connector_gateway()
    return {
        "provider_preference": os.environ.get(
            "COST_OPS_MODEL_PROVIDER", "auto"),
        "sprites_gemini_gateway": os.environ.get(
            "SPRITES_GEMINI_GATEWAY", DEFAULT_SPRITES_GEMINI_GATEWAY),
        "gemini_model": os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        "deepseek_connector_gateway": gateway,
        "deepseek_model": os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"),
        "gemini_key_configured": bool(
            os.environ.get("GEMINI_API_KEY", "").strip()),
        "research": "Gemini knowledge research first (labelled "
                    "UNVERIFIED); google_search grounding only if "
                    "knowledge cannot identify the business; direct "
                    "API first if GEMINI_API_KEY is configured, "
                    "Sprites connector skipped when sprite.internal "
                    "does not resolve here; successful research and "
                    "narrative cached in memory 6h per brand; "
                    "transient 429/5xx/timeout retried 3x with backoff; "
                    "persistent failure returns research unavailable "
                    "with status class; COST_OPS_RESEARCH=off disables",
        "cache_ttl_seconds": _cache_ttl_seconds(),
        "connector_route_skipped": _skip_connector_route(
            os.environ.get("COST_OPS_MODEL_PROVIDER", "auto")
            .strip().lower() or "auto"),
        "fallback": "deterministic evidence-cited narrative",
        "note": "Connector credentials stay in the Sprites connector, "
                "outside this code; gateway calls send no Authorization.",
    }


# ---------------------------------------------------------------------------
# Web demo (stdlib only) + connector-ready API
# ---------------------------------------------------------------------------

_FONT_LINKS = (
    "<link rel='preconnect' href='https://fonts.googleapis.com'>"
    "<link rel='preconnect' href='https://fonts.gstatic.com' crossorigin>"
    "<link href='https://fonts.googleapis.com/css2?"
    "family=Bricolage+Grotesque:opsz,wght@12..96,500;12..96,700;12..96,800"
    "&family=Instrument+Sans:wght@400;500;600;700"
    "&family=Space+Mono:wght@400;700&display=swap' rel='stylesheet'>")

_PAGE_CSS = """
:root{color-scheme:light;--ink:#17130a;--ink2:#241d10;--paper:#faf7f1;
--cream:#f3ecdd;--gold:#a87f14;--bright:#c9a227;--card:#fffdf8;
--muted:#6b6252;--line:#e7ddc8;--bad:#9c2b2b;--good:#1d6b45;
--shadow:0 24px 60px rgba(23,19,10,.13);--radius:22px}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{font-family:'Instrument Sans',system-ui,-apple-system,sans-serif;
background:var(--paper);color:var(--ink);margin:0;line-height:1.55;
overflow-x:hidden}
body::before{content:'';position:fixed;inset:-30vmax auto auto -20vmax;
width:70vmax;height:70vmax;border-radius:50%;pointer-events:none;z-index:0;
background:radial-gradient(circle,rgba(201,162,39,.20),transparent 62%);
animation:drift 16s ease-in-out infinite alternate}
body::after{content:'';position:fixed;inset:auto -25vmax -35vmax auto;
width:65vmax;height:65vmax;border-radius:50%;pointer-events:none;z-index:0;
background:radial-gradient(circle,rgba(168,127,20,.14),transparent 62%);
animation:drift 20s ease-in-out infinite alternate-reverse}
@keyframes drift{from{transform:translate(0,0) scale(1)}
to{transform:translate(6vmax,4vmax) scale(1.12)}}
@keyframes rise{from{opacity:0;transform:translateY(22px)}
to{opacity:1;transform:none}}
@keyframes pulse-dot{0%,100%{transform:scale(1);opacity:1}
50%{transform:scale(1.55);opacity:.55}}
@keyframes barload{from{width:4%}to{width:92%}}
main{position:relative;z-index:1;max-width:920px;margin:0 auto;
padding:1.4rem 1.1rem 4rem}
.topbar{display:flex;justify-content:space-between;align-items:center;
gap:1rem;padding:.4rem 0 2.2rem;animation:rise .7s both}
.logo{font-family:'Bricolage Grotesque',sans-serif;font-weight:800;
font-size:1.15rem;letter-spacing:-.02em}
.logo em{color:var(--gold);font-style:normal}
.pill{display:inline-flex;align-items:center;gap:.5rem;border:1px solid var(--line);
background:rgba(255,253,248,.82);backdrop-filter:blur(8px);
border-radius:999px;padding:.42rem .85rem;font-family:'Space Mono',monospace;
font-size:.72rem;letter-spacing:.08em;text-transform:uppercase}
.dot{width:8px;height:8px;border-radius:50%;background:var(--good);
animation:pulse-dot 1.8s infinite}
.eyebrow{font-family:'Space Mono',monospace;letter-spacing:.16em;
text-transform:uppercase;font-size:.72rem;color:var(--gold);font-weight:700;
margin:0 0 .8rem}
h1,h2,h3{font-family:'Bricolage Grotesque',sans-serif;letter-spacing:-.025em}
h1{font-size:clamp(2.7rem,8.5vw,5.2rem);line-height:.98;margin:0 0 1rem;
font-weight:800}
h1 .accent{color:var(--gold);font-style:italic}
h2{font-size:clamp(1.45rem,4vw,2rem);line-height:1.1;margin:.2rem 0 .7rem}
h3{font-size:1.08rem;margin:1.1rem 0 .45rem}
.lede{color:var(--muted);font-size:clamp(1.02rem,2.6vw,1.22rem);
max-width:62ch;margin:0}
.hero{animation:rise .8s .05s both}
.hero .lede strong{color:var(--ink)}
.steps{display:grid;grid-template-columns:repeat(3,1fr);gap:.8rem;
margin:2rem 0 1.2rem}
.step{background:rgba(255,253,248,.78);border:1px solid var(--line);
border-radius:18px;padding:1rem;animation:rise .8s both;
transition:transform .35s cubic-bezier(.2,.8,.2,1),box-shadow .35s}
.step:nth-child(2){animation-delay:.12s}.step:nth-child(3){animation-delay:.24s}
.step:hover{transform:translateY(-5px);box-shadow:var(--shadow)}
.step .num{font-family:'Space Mono',monospace;color:var(--gold);
font-size:.78rem;font-weight:700}
.step b{display:block;font-family:'Bricolage Grotesque',sans-serif;
font-size:1.05rem;margin:.35rem 0 .25rem}
.step p{margin:0;color:var(--muted);font-size:.92rem}
.card{background:var(--card);border:1px solid var(--line);
border-radius:var(--radius);padding:1.35rem 1.4rem;margin:1rem 0;
box-shadow:0 10px 34px rgba(23,19,10,.06);animation:rise .8s .15s both}
.samples{display:flex;gap:.55rem;flex-wrap:wrap;margin:1.1rem 0 .4rem}
button{font:inherit;cursor:pointer;border-radius:999px;
border:1px solid var(--gold);background:transparent;color:var(--ink);
padding:.58rem 1rem;font-weight:600;font-size:.92rem;
transition:transform .25s,background .25s,color .25s,box-shadow .25s}
button:hover{background:var(--ink);color:var(--paper);
transform:translateY(-2px);box-shadow:0 12px 26px rgba(23,19,10,.18)}
button.primary{position:relative;overflow:hidden;background:var(--ink);
color:var(--paper);border-color:var(--ink);width:100%;padding:1.05rem;
margin-top:1.2rem;font-family:'Bricolage Grotesque',sans-serif;
font-size:1.12rem;font-weight:700}
button.primary::after{content:'';position:absolute;inset:0;
background:linear-gradient(105deg,transparent 35%,rgba(201,162,39,.45) 50%,
transparent 65%);transform:translateX(-120%);transition:transform .7s}
button.primary:hover::after{transform:translateX(120%)}
button.primary:disabled{opacity:.75;cursor:wait;transform:none}
label{display:block;margin:1rem 0 .35rem;font-weight:600;font-size:.94rem}
label .opt{color:var(--muted);font-weight:400}
input,textarea{width:100%;padding:.85rem 1rem;border:1.5px solid var(--line);
border-radius:14px;background:var(--paper);color:var(--ink);font:inherit;
transition:border-color .25s,box-shadow .25s}
input:focus,textarea:focus{outline:none;border-color:var(--bright);
box-shadow:0 0 0 4px rgba(201,162,39,.18)}
#brand{font-family:'Bricolage Grotesque',sans-serif;font-size:clamp(1.3rem,4vw,1.7rem);
font-weight:700;padding:1.05rem 1.15rem}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:0 1rem}
.hint{color:var(--muted);font-size:.88rem}
.mono{font-family:'Space Mono',monospace;font-size:.8rem}
details.overrides{margin-top:1.2rem;border:1px dashed var(--line);
border-radius:16px;padding:.9rem 1.1rem;background:rgba(243,236,221,.45)}
details.overrides summary{cursor:pointer;font-weight:700;
font-family:'Bricolage Grotesque',sans-serif}
.check{display:flex;gap:.55rem;align-items:flex-start;margin-top:1.1rem;
font-weight:600}.check input{width:auto;margin-top:.25rem}
.progress{display:none;height:6px;border-radius:99px;background:var(--cream);
overflow:hidden;margin-top:1rem}
.progress i{display:block;height:100%;border-radius:99px;
background:linear-gradient(90deg,var(--gold),var(--bright));
animation:barload 14s ease-out forwards}
form.busy .progress{display:block}
.verdict{border-left:6px solid var(--gold)}
.verdict.refused{border-left-color:var(--bad)}
.verdict.modelled{border-left-color:var(--good)}
.badge{display:inline-block;font-family:'Space Mono',monospace;font-size:.72rem;
letter-spacing:.1em;text-transform:uppercase;border:1px solid var(--line);
border-radius:999px;padding:.32rem .7rem;background:var(--cream)}
.badge.good{color:var(--good)}.badge.bad{color:var(--bad)}
.metrics{display:grid;
grid-template-columns:repeat(auto-fit,minmax(min(165px,100%),1fr));
gap:.8rem;margin-top:1rem}
.metric{border:1px solid var(--line);border-radius:18px;padding:1rem;
background:linear-gradient(160deg,#fffdf8,var(--cream));min-width:0;
overflow:hidden;transition:transform .3s,box-shadow .3s}
.metric:hover{transform:translateY(-4px);box-shadow:var(--shadow)}
.metric b{display:block;font-family:'Bricolage Grotesque',sans-serif;
font-size:clamp(1.05rem,3.4vw,1.8rem);letter-spacing:-.02em;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.metric span{color:var(--muted);font-size:.84rem;overflow-wrap:anywhere}
.sanity-warning{border:1px solid #e3c2b8;border-left:6px solid var(--bad);
border-radius:14px;padding:.85rem 1rem;margin-top:1rem;background:#fdf3ef;
color:#5c2a1e;overflow-wrap:anywhere}
.scenario{display:grid;grid-template-columns:86px minmax(0,1fr) auto;
gap:.8rem;align-items:center;margin:.65rem 0}
.scenario .bar{height:12px;background:var(--cream);border-radius:99px;
overflow:hidden;min-width:0}
.scenario .fill{height:100%;border-radius:99px;min-width:3%;
background:linear-gradient(90deg,var(--gold),var(--bright));
animation:rise .9s both}
.scenario .lab{font-family:'Space Mono',monospace;font-size:.78rem;
text-transform:uppercase;letter-spacing:.08em}
.scenario .val{font-weight:700;font-family:'Bricolage Grotesque',sans-serif;
font-size:clamp(.82rem,2.4vw,1rem);white-space:nowrap;text-align:right}
table{width:100%;border-collapse:collapse;font-size:.93rem}
th,td{text-align:left;padding:.65rem .5rem;border-bottom:1px solid var(--line);
vertical-align:top}
th{font-family:'Space Mono',monospace;font-size:.72rem;letter-spacing:.08em;
text-transform:uppercase;color:var(--muted)}
.rangebar{height:7px;background:var(--cream);border-radius:99px;
position:relative;margin-top:.4rem;min-width:110px}
.rangebar i{position:absolute;top:-3px;width:13px;height:13px;border-radius:50%;
background:var(--ink);border:3px solid var(--bright);transform:translateX(-50%)}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:1rem}
pre{white-space:pre-wrap;background:var(--paper);border:1px solid var(--line);
padding:1rem;border-radius:14px;overflow:auto;font-size:.86rem}
details{margin-top:1rem}summary{cursor:pointer;font-weight:600}
a{color:var(--gold);font-weight:600}
li{margin:.35rem 0}.src{color:var(--muted);font-size:.85rem}
.narrative-card{background:linear-gradient(165deg,#fffdf8,var(--cream))}
.narrative-body{max-width:72ch}
.narrative-body p{margin:.55rem 0;color:#2c2517}
.narrative-heading{font-family:'Bricolage Grotesque',sans-serif;
font-size:1.02rem;letter-spacing:.01em;margin:1.25rem 0 .5rem;
padding-top:1rem;border-top:1px solid var(--line);color:var(--ink);
display:flex;align-items:center;gap:.55rem}
.narrative-heading::before{content:'';width:22px;height:3px;border-radius:99px;
background:linear-gradient(90deg,var(--gold),var(--bright));flex:none}
.narrative-body>.narrative-heading:first-child{margin-top:.2rem;
padding-top:0;border-top:0}
.narrative-body ul,.narrative-body ol{margin:.45rem 0 .8rem;padding:0;
list-style:none}
.narrative-body li{position:relative;margin:.5rem 0;padding-left:1.35rem}
.narrative-body ul li::before{content:'';position:absolute;left:.1rem;
top:.62em;width:7px;height:7px;border-radius:50%;
background:var(--bright);box-shadow:0 0 0 3px rgba(201,162,39,.18)}
.narrative-body ol{counter-reset:narr}
.narrative-body ol li{counter-increment:narr}
.narrative-body ol li::before{content:counter(narr);position:absolute;
left:0;top:.05em;font-family:'Space Mono',monospace;font-size:.72rem;
font-weight:700;color:var(--gold)}
.narrative-body strong{color:var(--ink);font-weight:700}
.narrative-body code{font-family:'Space Mono',monospace;font-size:.86em;
background:var(--cream);border:1px solid var(--line);border-radius:6px;
padding:.05rem .32rem}
.cite{display:inline-block;font-family:'Space Mono',monospace;
font-size:.72rem;font-weight:700;color:var(--gold);background:var(--cream);
border:1px solid var(--line);border-radius:999px;padding:.02rem .42rem;
vertical-align:.08em}
.footer{color:var(--muted);font-size:.88rem;text-align:center;
margin-top:2.4rem}
@media(max-width:640px){.steps,.cols,.grid{grid-template-columns:1fr}
main{padding-top:.8rem}.card{padding:1.1rem}
.scenario{grid-template-columns:64px minmax(0,1fr)}
.scenario .val{grid-column:2;text-align:left}
table{font-size:.86rem}th:nth-child(3),td:nth-child(3){display:none}}
@media(prefers-reduced-motion:reduce){*{animation:none!important;
transition:none!important}html{scroll-behavior:auto}}
"""

FORM_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cost Ops Level 0 Agent</title>__FONTS__<style>__CSS__</style></head>
<body><main>
<header class="topbar"><div class="logo">Cost Ops <em>Level 0</em></div>
<span class="pill"><span class="dot"></span>Fly.io Sprite &middot; Hack-mas</span>
</header>
<section class="hero">
<p class="eyebrow">Outside-in operations teardown</p>
<h1>Name a business.<br>Watch the <span class="accent">money leak</span> appear.</h1>
<p class="lede">You do not need to know their volume, minutes or wages.
<strong>Just give me the business name.</strong> The agent researches it
independently with Gemini grounded search, reads its public website,
infers the workflow, estimates every cost driver as an honest
low/base/high range, then runs deterministic maths with a 50% haircut.
A personal portfolio gets an honest refusal, never invented savings.</p>
</section>
<section class="steps" aria-label="How it works">
<div class="step"><span class="num">01 / RESEARCH</span>
<b>Gemini searches first</b><p>Grounded web research finds the business,
its website, scale signals and competitors. Unverified knowledge is
labelled as such.</p></div>
<div class="step"><span class="num">02 / ESTIMATE</span>
<b>Ranges, not fake precision</b><p>Volume, minutes, wage and failure
drivers are estimated with rationale. You may override any figure you
actually know.</p></div>
<div class="step"><span class="num">03 / CALCULATE</span>
<b>Code does the maths</b><p>Low, base and high scenarios, 50% haircut,
qualification questions and a 14-day pilot. Human approves every step.</p></div>
</section>
<div class="samples" aria-label="Demo samples">
<button type="button" id="sample-name">Sample 1: research by name only</button>
<button type="button" id="sample-portfolio">Sample 2: portfolio refusal</button>
<button type="button" id="sample-logistics">Sample 3: fictional logistics</button>
<button type="button" id="sample-clear">Clear</button>
</div>
<p class="hint">Sample 1 is the real test: one name, nothing else.
Sample 2 proves the honesty gate on a real portfolio. Sample 3 is
clearly fictional and works even if research is unavailable.</p>
<form method="post" action="/teardown" class="card" id="teardown-form">
<label for="brand">Business name</label>
<input id="brand" name="brand" required placeholder="e.g. Heyfood" autocomplete="off">
<label for="website">Website <span class="opt">(optional, I can find it)</span></label>
<input id="website" name="website" placeholder="https://example.com" autocomplete="off">
<label for="notes">Anything you observed <span class="opt">(optional)</span></label>
<textarea id="notes" name="notes" rows="3" placeholder="Channels, delays, reviews, manual tracking..."></textarea>
<details class="overrides">
<summary>Know the real numbers? Override my estimates (optional)</summary>
<p class="hint">Leave blank and the agent estimates each driver as a
range. Anything you enter here replaces that estimate in every scenario.</p>
<div class="grid">
<div><label for="unit">Unit</label>
<input id="unit" name="unit" placeholder="order / article / transaction / booking"></div>
<div><label for="volume_per_day">Volume per day</label>
<input id="volume_per_day" name="volume_per_day" type="number" step="any" placeholder="estimated if blank"></div>
<div><label for="manual_minutes_per_unit">Manual minutes per unit today</label>
<input id="manual_minutes_per_unit" name="manual_minutes_per_unit" type="number" step="any" placeholder="estimated if blank"></div>
<div><label for="target_minutes_per_unit">Target minutes per unit</label>
<input id="target_minutes_per_unit" name="target_minutes_per_unit" type="number" step="any" placeholder="estimated if blank"></div>
<div><label for="wage_per_hour">Wage per hour, fully loaded</label>
<input id="wage_per_hour" name="wage_per_hour" type="number" step="any" placeholder="estimated if blank"></div>
<div><label for="failure_rate">Failure rate, 0 to 1</label>
<input id="failure_rate" name="failure_rate" type="number" step="any" placeholder="e.g. 0.08"></div>
<div><label for="cost_per_failure">Cost per failure</label>
<input id="cost_per_failure" name="cost_per_failure" type="number" step="any" placeholder="estimated if blank"></div>
</div>
</details>
<label class="check"><input type="checkbox" name="narrative" value="on" checked>
<span>Add evidence-cited narrative (Gemini Sprites connector first,
deterministic summary if unavailable)</span></label>
<p class="hint" id="form-error" role="alert" hidden></p>
<button class="primary" type="submit" id="submit-btn">Research and build teardown</button>
<div class="progress" aria-hidden="true"><i></i></div>
<p class="hint" id="busy-note" hidden>Researching the business, reading
public pages, estimating ranges, running the maths. This can take a
little while.</p>
<p class="hint">Nothing is sent anywhere. Model credentials stay in the
Sprites connector, outside this page and outside the code. Estimates are
labelled with ranges and rationale, never presented as company data.</p>
</form>
<p class="footer">Built by Tony for @flydotio Hack-mas. Gemini researches
and narrates through a Sprites connector. Code calculates. Human approves.</p>
<script>
const F=id=>document.getElementById(id);
const set=(id,v)=>{F(id).value=v};
const clearAll=()=>{document.querySelectorAll('#teardown-form input:not([type=checkbox]),#teardown-form textarea').forEach(e=>e.value='')};
F('sample-clear').onclick=clearAll;
F('sample-name').onclick=()=>{clearAll();set('brand','Heyfood');F('brand').focus();};
F('sample-portfolio').onclick=()=>{clearAll();
 set('brand','Muiz Anthony Portfolio');
 set('website','https://muizanthonyportfolio.vercel.app');
 set('notes','Personal portfolio website. Enquiries by email and WhatsApp.');
 F('brand').focus();};
F('sample-logistics').onclick=()=>{clearAll();
 set('brand','Fictional Logistics Co (demo sample)');
 set('notes','FICTIONAL DEMO DATA. Logistics delivery dispatch rider courier. Delivery requests come by WhatsApp and phone. Public reviews mention delay and no rider. Status tracked in a spreadsheet. Manual confirmation for every order. Book now, opening hours.');
 F('brand').focus();};
F('teardown-form').addEventListener('submit',e=>{
 const manual=F('manual_minutes_per_unit').value;
 const target=F('target_minutes_per_unit').value;
 if(manual!==''&&target!==''&&Number(target)>Number(manual)){
  e.preventDefault();
  const err=F('form-error');
  err.textContent='Your target minutes override is higher than your manual minutes override. Lower the target or raise manual minutes, then try again.';
  err.hidden=false;F('target_minutes_per_unit').focus();return;
 }
 F('form-error').hidden=true;
 const b=F('submit-btn');b.disabled=true;
 b.textContent='Researching...';F('busy-note').hidden=false;
 F('teardown-form').classList.add('busy');});
</script>
</main></body></html>""".replace("__CSS__", _PAGE_CSS).replace("__FONTS__", _FONT_LINKS)



_KNOWN_NARRATIVE_HEADINGS = (
    "What to Verify Before Quoting Savings",
    "Inference and Assumptions",
    "Where Money Leaks",
    "What to Fix First",
    "Evidence", "Inference", "Assumptions", "Verdict", "Summary",
    "Recommendation", "Next Steps", "Risks",
)


def _narrative_inline(escaped: str) -> str:
    """Inline markdown on already-escaped text. No raw HTML can survive."""
    out = re.sub(r"\[([^\]]+)\]\((?:https?://|mailto:)[^)\s]+\)",
                 r"\1", escaped)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"__([^_]+)__", r"<strong>\1</strong>", out)
    out = re.sub(r"(?<![\w*])\*([^\s*][^*]*?)\*(?![\w*])",
                 r"<em>\1</em>", out)
    out = re.sub(r"\[(E\d+)\]", r"<span class='cite'>[\1]</span>", out)
    return out


def render_narrative_html(text: str) -> str:
    """Render model narrative markdown safely.

    Handles proper line-based markdown and the messy single-paragraph
    form models often return (inline ### headings and * bullets).
    HTML is escaped before any markdown substitution, so model output
    can never inject markup.
    """
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    # Split inline headings/bullets onto their own lines.
    raw = re.sub(r"\s+(#{1,6}\s+)", r"\n\1", raw)
    raw = re.sub(r"\s+\*\s+(?=\*\*|[A-Z0-9])", "\n- ", raw)
    raw = re.sub(r"\s+[-\u2022]\s+(?=\*\*|[A-Z0-9])", "\n- ", raw)
    blocks: list[str] = []
    list_tag: str | None = None

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            blocks.append(f"</{list_tag}>")
            list_tag = None

    def add_item(tag: str, content: str) -> None:
        nonlocal list_tag
        if list_tag != tag:
            close_list()
            blocks.append(f"<{tag}>")
            list_tag = tag
        blocks.append(f"<li>{_narrative_inline(html.escape(content))}</li>")

    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            close_list()
            continue
        heading = re.match(r"#{1,6}\s+(.*)$", line)
        if heading:
            close_list()
            title = heading.group(1).strip().strip("*# ").strip()
            rest = ""
            for known in _KNOWN_NARRATIVE_HEADINGS:
                if title.lower().startswith(known.lower()) and \
                        len(title) > len(known):
                    tail = title[len(known):].lstrip(" :.-")
                    # Only split when the tail reads as body text, so a
                    # longer genuine heading is left intact.
                    if len(tail.split()) >= 4:
                        title, rest = known, tail
                    break
            blocks.append(
                "<h3 class='narrative-heading'>"
                + _narrative_inline(html.escape(title)) + "</h3>")
            if rest:
                blocks.append(
                    f"<p>{_narrative_inline(html.escape(rest))}</p>")
            continue
        bullet = re.match(r"[-*\u2022]\s+(.*)$", line)
        if bullet:
            add_item("ul", bullet.group(1).strip())
            continue
        numbered = re.match(r"\d+[.)]\s+(.*)$", line)
        if numbered:
            add_item("ol", numbered.group(1).strip())
            continue
        close_list()
        blocks.append(f"<p>{_narrative_inline(html.escape(line))}</p>")
    close_list()
    return "<div class='narrative-body'>" + "".join(blocks) + "</div>"


def render_result_html(report: dict[str, Any]) -> str:
    esc = html.escape
    modelled = bool(report.get("cost_model"))
    cls = report.get("site_classification") or {}
    research = report.get("research") or {}
    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>Teardown: {esc(str(report.get('brand', '')))}</title>"
        + _FONT_LINKS + f"<style>{_PAGE_CSS}</style></head><body><main>",
        "<header class='topbar'><div class='logo'>Cost Ops <em>Level 0</em></div>"
        "<span class='pill'><span class='dot'></span>Teardown complete</span></header>",
        "<section class='hero'><p class='eyebrow'>Level 0 teardown</p>",
        f"<h1>{esc(str(report.get('brand', '')))}</h1>",
    ]
    if report.get("website"):
        parts.append(f"<p class='lede'>{esc(str(report['website']))}</p>")
    parts.append("</section>")
    research_unavailable = bool(report.get("research_unavailable"))
    badge = ("<span class='badge good'>Modelled estimate</span>" if modelled
             else "<span class='badge bad'>Research unavailable</span>"
             if research_unavailable
             else "<span class='badge bad'>Honest refusal</span>")
    heading = ("Where the money leaks" if modelled
               else "Research unavailable. Please retry."
               if research_unavailable
               else "No cost model. Honest refusal.")
    parts.append(
        f"<section class='card verdict {'modelled' if modelled else 'refused'}'>"
        f"{badge}<h2>{heading}</h2>"
        f"<p>{esc(str(report.get('plain_verdict', '')))}</p>"
        f"<p class='hint'>Classification: {esc(str(cls.get('site_type', report.get('workflow_type', 'unknown'))))}"
        f" &middot; Workflow: {esc(str(report.get('workflow_type', '')))}"
        f" &middot; Research: {esc(str(research.get('mode', 'none')))}</p></section>")
    if modelled:
        m, inp = report["cost_model"], report.get("inputs") or {}
        cur, unit = inp.get("currency", "NGN"), inp.get("unit", "unit")
        scen = m.get("scenarios") or {}
        parts.append("<section class='card'><p class='eyebrow'>Base scenario</p>"
                     "<h2>Cost model</h2><div class='metrics'>")
        for label, value in (
                (f"Current cost per {unit}", m["current_total_per_unit"]),
                (f"Target cost per {unit}", m["optimized_total_per_unit"]),
                (f"Conservative saving per {unit}",
                 m["conservative_saving_per_unit"]),
                ("Conservative saving / month",
                 m["conservative_monthly_saving"])):
            exact = money(value, cur)
            parts.append(
                f"<div class='metric'><b title='{esc(exact)}' "
                f"aria-label='{esc(label)}: {esc(exact)}'>"
                f"{esc(money_compact(value, cur))}</b>"
                f"<span>{esc(label)}</span></div>")
        parts.append(
            "</div><p class='hint'>Independently estimated drivers, "
            "50% haircut applied. Not company data. Exact base "
            "conservative saving: "
            f"{esc(money(m['conservative_monthly_saving'], cur))}/month "
            "(cards show compact figures; hover for exact).</p>")
        vol = report.get("volume_sanity") or {}
        if vol.get("status") == "warning":
            parts.append(
                "<div class='sanity-warning' role='alert'><b>Volume "
                "sanity warning.</b> "
                f"{esc(str(vol.get('warning', '')))}</div>")
        if scen:
            top = max(scen[s]["conservative_monthly_saving"]
                      for s in ("low", "base", "high")) or 1
            parts.append("<h3>Conservative monthly saving by scenario (stress range: all drivers move together)</h3>")
            for label in ("low", "base", "high"):
                value = scen[label]["conservative_monthly_saving"]
                width = max(3, round(100 * value / top))
                exact = money(value, cur)
                parts.append(
                    f"<div class='scenario'><span class='lab'>{label}</span>"
                    f"<span class='bar'><span class='fill' "
                    f"style='display:block;width:{width}%'></span></span>"
                    f"<span class='val' title='{esc(exact)} per month'>"
                    f"{esc(money_compact(value, cur))}</span></div>")
        parts.append("</section>")
        estimates = report.get("estimates") or {}
        if estimates.get("drivers"):
            parts.append("<section class='card'><p class='eyebrow'>No user inputs needed</p>"
                         "<h2>Estimated drivers</h2>"
                         f"<p class='hint'>{esc(str(estimates.get('method', '')))}</p>"
                         "<table><tr><th>Driver</th><th>Low / base / high</th>"
                         "<th>Basis and rationale</th></tr>")
            for name, d in estimates["drivers"].items():
                span = (d["high"] - d["low"]) or 1
                pos = round(100 * (d["base"] - d["low"]) / span)
                parts.append(
                    f"<tr><td><b>{esc(name)}</b>"
                    + ("<br><span class='badge'>override</span>"
                       if d.get("overridden") else "")
                    + f"</td><td>{d['low']:g} / <b>{d['base']:g}</b> / {d['high']:g}"
                    f"<span class='rangebar' style='display:block'>"
                    f"<i style='left:{pos}%'></i></span></td>"
                    f"<td>{esc(str(d['basis']))}. {esc(str(d['rationale']))}</td></tr>")
            parts.append("</table></section>")
    if research.get("summary") or research.get("sources") or \
            research.get("failures"):
        parts.append("<section class='card'><p class='eyebrow'>Independent research</p>"
                     f"<h2>{'Research unavailable' if research.get('unavailable') else 'What Gemini found'}</h2>"
                     f"<p><span class='badge'>{esc(str(research.get('mode', '')))}</span> "
                     f"{esc(str(research.get('note', '')))}</p>")
        if research.get("summary"):
            parts.append(f"<p>{esc(str(research['summary']))}</p>")
        if research.get("sources"):
            parts.append("<ul>" + "".join(
                f"<li><a href='{esc(str(s.get('url', '')))}'>"
                f"{esc(str(s.get('title') or s.get('url', '')))}</a></li>"
                for s in research["sources"]) + "</ul>")
        parts.append("</section>")
    narrative = report.get("narrative")
    if narrative:
        parts.append(
            "<section class='card narrative-card'>"
            "<p class='eyebrow'>Narrative</p>"
            + render_narrative_html(str(narrative.get('text', '')))
            + f"<p class='src'>Provider: {esc(str(narrative.get('provider', '')))}"
            ". Maths is deterministic code; the model researches and "
            "narrates, and must cite evidence.</p></section>")
    if report.get("current_workflow") or report.get("likely_cost_leaks"):
        parts.append("<div class='cols'>")
        if report.get("current_workflow"):
            parts.append("<section class='card'><h2>Workflow inference</h2><ol>"
                         + "".join(f"<li>{esc(s)}</li>"
                                   for s in report["current_workflow"])
                         + "</ol><p class='hint'>Inferred from workflow type "
                           "and evidence. Confirm with the team.</p></section>")
        if report.get("likely_cost_leaks"):
            parts.append("<section class='card'><h2>Likely cost leaks</h2><ul>"
                         + "".join(f"<li>{esc(s)}</li>"
                                   for s in report["likely_cost_leaks"])
                         + "</ul></section>")
        parts.append("</div>")
    if report.get("pages_checked"):
        parts.append("<section class='card'><h2>Public pages checked</h2><ul>"
                     + "".join(f"<li>{esc(pg['url'])}</li>"
                               for pg in report["pages_checked"])
                     + "</ul></section>")
    sig = report.get("outside_in_signals") or {}
    if sig:
        parts.append("<section class='card'><p class='eyebrow'>"
                     "Outside-in triangulation</p><h2>Signals behind "
                     "the estimates</h2><p class='hint'>Proxies only, "
                     "each labelled. None of this is company data.</p><ul>")
        for line in _signal_lines(report)[3:]:
            parts.append(f"<li>{esc(line[2:])}</li>")
        parts.append("</ul></section>")
    parts.append("<section class='card'><h2>Evidence (sourced)</h2>")
    if report.get("evidence"):
        parts.append("<ul>" + "".join(
            f"<li>[E{i + 1}] {esc(e['snippet'])} "
            f"<span class='src'>({esc(e['source'])})</span></li>"
            for i, e in enumerate(report["evidence"])) + "</ul>")
    else:
        parts.append("<p>No sourced evidence snippets yet.</p>")
    parts.append("<h3>Competitors</h3>")
    if report.get("competitors"):
        parts.append("<ul>" + "".join(
            f"<li>{esc(c['name'])} <span class='src'>"
            f"[{esc(c.get('label', 'competitor'))}] "
            f"({esc(c['basis'])})</span></li>"
            for c in report["competitors"]) + "</ul>")
        if report.get("competitors_note"):
            parts.append(f"<p class='hint'>{esc(report['competitors_note'])}</p>")
    else:
        parts.append("<p>Research returned no competitors for this run; "
                     "verify the competitive set before pitching. "
                     "Competitors are context only, never an input to "
                     "the cost maths.</p>")
    parts.append("</section>")
    if report.get("optimized_workflow"):
        parts.append("<section class='card'><h2>Optimized workflow</h2><ul>"
                     + "".join(f"<li>{esc(s)}</li>"
                               for s in report["optimized_workflow"])
                     + "</ul></section>")
    if report.get("evidence_gaps"):
        parts.append("<section class='card'><h2>Evidence gaps</h2><ul>"
                     + "".join(f"<li>{esc(g)}</li>"
                               for g in report["evidence_gaps"])
                     + "</ul></section>")
    if report.get("qualification_questions"):
        parts.append("<section class='card'><h2>Qualification questions</h2>"
                     "<p class='hint'>Verify the estimates before quoting "
                     "them as real.</p><ul>"
                     + "".join(f"<li>{esc(q)}</li>"
                               for q in report["qualification_questions"])
                     + "</ul></section>")
    if report.get("pilot_plan"):
        parts.append("<section class='card'><h2>14-day pilot plan</h2><ul>"
                     + "".join(f"<li>{esc(s)}</li>"
                               for s in report["pilot_plan"])
                     + "</ul></section>")
    parts.append(
        "<details><summary>Full markdown report</summary>"
        f"<pre>{esc(render_markdown(report))}</pre></details>"
        "<p><a href='/'>Run another teardown</a></p>"
        "<p class='footer'>Gemini researches through a Sprites connector. "
        "Code calculates. Human approves.</p></main></body></html>")
    return "".join(parts)


def inputs_from_mapping(data: dict[str, Any]) -> Inputs:
    allowed = set(Inputs.__dataclass_fields__) - {"supplied_fields"}
    clean: dict[str, Any] = {}
    for key, value in data.items():
        if key not in allowed or value in ("", None):
            continue
        if key in ("brand", "website", "notes", "unit", "currency"):
            clean[key] = str(value).strip()
        else:
            clean[key] = float(value)
    clean = {k: v for k, v in clean.items() if v != ""}
    return Inputs(**clean, supplied_fields=tuple(sorted(clean)))


def _fetch_into(inp: Inputs, fetcher) -> tuple[str, str, bool, list]:
    """Fetch inp.website read-only. Returns text, error, fetched, pages."""
    try:
        if fetcher is None:
            bundle = fetch_website_bundle(inp.website)
            return bundle["text"], "", True, bundle["pages"]
        result = fetcher(inp.website)
        if isinstance(result, dict) and "pages" in result:
            pages = result["pages"]
            return (result.get("text", chr(10).join(
                pg.get("text", "") for pg in pages)), "", True, pages)
        if isinstance(result, dict):
            return result.get("text", ""), "", True, [result]
        text = str(result)
        return text, "", True, [{"url": inp.website, "title": "",
                                  "headings": [], "meta_description": "",
                                  "text": text, "links": []}]
    except Exception as exc:  # fetch/SSRF/DNS failures all mean no evidence
        return "", str(exc) or exc.__class__.__name__, False, []


def process_request(data: dict[str, Any], fetcher=None,
                    researcher=None) -> dict[str, Any]:
    """Name-first entry point.

    Only brand is required. Website/notes optional; manual cost drivers
    are optional overrides. The agent fetches a supplied website,
    researches the business by name with Gemini (knowledge first,
    grounded only if unidentified; 6h in-memory cache per brand),
    fetches a discovered website, classifies, estimates driver ranges,
    and runs deterministic low/base/high maths with a 50% haircut.
    fetcher/researcher are injectable for tests.
    """
    data = dict(data)
    fetch_opt_out = data.pop("fetch_website", True) is False
    research_opt_out = data.pop("research", True) is False
    want_narrative = data.pop("narrative", False) in (True, "true", "1", "on", "yes")
    inp = inputs_from_mapping(data)
    if not inp.brand.strip():
        raise ValueError("brand is required")
    outside_text, fetch_error, fetched, pages = "", "", False, []
    if inp.website and not fetch_opt_out:
        outside_text, fetch_error, fetched, pages = _fetch_into(inp, fetcher)
    preliminary = classify_site(
        " ".join([inp.notes, outside_text]), inp.brand, inp.website)
    research: dict[str, Any] | None = None
    # A clear portfolio/blog needs no research spend to refuse honestly.
    if not research_opt_out and preliminary["site_type"] not in (
            "personal portfolio", "content / blog"):
        try:
            research = (researcher or gemini_research)(
                inp.brand, inp.website, inp.notes)
        except Exception as exc:
            research = _research_failure_record([{
                **_failure("exception",
                           detail=f"research raised {type(exc).__name__}"),
                "provider": "researcher", "research_mode": "grounded"}])
    if research and not inp.website and research.get("website") \
            and not fetch_opt_out:
        found = str(research["website"]).strip()
        if found.startswith(("http://", "https://")):
            candidate = replace(inp, website=found)
            text, error, ok, found_pages = _fetch_into(candidate, fetcher)
            research = {**research, "website_found": found,
                        "website_fetch_error": error}
            if ok:
                inp, outside_text, fetched, pages = \
                    candidate, text, True, found_pages
                fetch_error = ""
    competitor_pages, competitor_error = None, ""
    if research and not fetch_opt_out:
        for comp in research.get("competitors") or []:
            comp_url = str(comp.get("website") or "").strip() \
                if isinstance(comp, dict) else ""
            if comp_url.startswith(("http://", "https://")):
                _, competitor_error, comp_ok, comp_pages = _fetch_into(
                    replace(inp, website=comp_url), fetcher)
                if comp_ok:
                    competitor_pages = comp_pages[:3]
                break
    report = build_report(inp, outside_text, website_fetched=fetched,
                          fetch_error=fetch_error, pages=pages,
                          research=research,
                          competitor_pages=competitor_pages,
                          competitor_fetch_error=competitor_error)
    if want_narrative:
        report["narrative"] = model_narrative(report)
    return report


def render_error_html(message: str) -> str:
    """Friendly browser error page; never raw JSON in the web UI."""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Check your inputs - Cost Ops Level 0 Agent</title>
{_FONT_LINKS}<style>{_PAGE_CSS}</style></head>
<body><main><section class="card">
<p class="eyebrow">One small fix</p>
<h1>Check your inputs</h1>
<p class="lede">{html.escape(message)}</p>
<p><a href="/">Go back and try again</a></p>
</section></main></body></html>"""


def _error_response(path: str, exc: Exception) -> tuple[bytes, str, int]:
    if path == "/teardown":
        return (render_error_html(str(exc)).encode(),
                "text/html; charset=utf-8", 400)
    return (json.dumps({"error": str(exc)}).encode(),
            "application/json", 400)


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._send(b'{"ok": true}', "application/json")
        elif self.path == "/api/provider-status":
            self._send(json.dumps(provider_status(), indent=2).encode(),
                       "application/json")
        elif self.path in ("/", "/index.html"):
            self._send(FORM_HTML.encode(), "text/html; charset=utf-8")
        else:
            self._send(b"not found", "text/plain", 404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        try:
            if self.path in ("/api/teardown", "/connector/event"):
                # Connector-ready: any Sprites connector or webhook can POST
                # the same JSON shape the CLI accepts. Nothing is sent out.
                data = json.loads(raw.decode("utf-8") or "{}")
                if self.path == "/connector/event":
                    data = data.get("payload", data)
                report = process_request(data)
                self._send(json.dumps(report, indent=2).encode(), "application/json")
            elif self.path == "/teardown":
                form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
                report = process_request(form)
                self._send(render_result_html(report).encode(),
                           "text/html; charset=utf-8")
            else:
                self._send(b"not found", "text/plain", 404)
        except (ValueError, json.JSONDecodeError) as exc:
            body, content_type, status = _error_response(self.path, exc)
            self._send(body, content_type, status)

    def log_message(self, *_args: Any) -> None:
        pass


def serve(host: str, port: int) -> None:
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Cost Ops Level 0 Agent on http://{host}:{port}")
    server.serve_forever()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Cost Ops Level 0 Agent")
    p.add_argument("--brand", default="", help="business name (only required input)")
    p.add_argument("--website", default="")
    p.add_argument("--notes", default="")
    p.add_argument("--unit", default=None, help="optional override; inferred from workflow")
    p.add_argument("--volume-per-day", type=float, default=None, help="optional override; estimated if omitted")
    p.add_argument("--operating-days", type=float, default=None)
    p.add_argument("--manual-minutes", type=float, default=None, help="optional override")
    p.add_argument("--target-minutes", type=float, default=None, help="optional override")
    p.add_argument("--wage-per-hour", type=float, default=None, help="optional override")
    p.add_argument("--currency", default=None)
    p.add_argument("--failure-rate", type=float, default=None, help="optional override")
    p.add_argument("--cost-per-failure", type=float, default=None, help="optional override")
    p.add_argument("--failure-reduction", type=float, default=None)
    p.add_argument("--haircut", type=float, default=None)
    p.add_argument("--pilot-cost", type=float, default=None)
    p.add_argument("--input", help="JSON file with Inputs fields")
    p.add_argument("--fetch", action="store_true",
                   help="(default) read-only fetch of --website")
    p.add_argument("--no-fetch", action="store_true",
                   help="do not fetch supplied/discovered website")
    p.add_argument("--no-research", action="store_true",
                   help="skip Gemini research; estimate from website/notes "
                        "evidence plus workflow benchmarks")
    p.add_argument("--narrative", action="store_true",
                   help="add evidence-cited narrative: Gemini Sprites connector, DeepSeek "
                        "Sprites connector first, Gemini fallback, then "
                        "deterministic summary")
    p.add_argument("--gemini", action="store_true",
                   help="alias for --narrative")
    p.add_argument("--provider-status", action="store_true",
                   help="print narrative provider discovery status and exit")
    p.add_argument("--json", action="store_true", help="output JSON instead of Markdown")
    p.add_argument("--out", help="write output to this file as well as stdout")
    p.add_argument("--serve", action="store_true", help="run the web demo")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    if args.provider_status:
        print(json.dumps(provider_status(), indent=2))
        return 0
    if args.serve:
        serve(args.host, args.port)
        return 0

    if args.input:
        data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    else:
        data = {"brand": args.brand, "website": args.website,
                "notes": args.notes, "unit": args.unit,
                "volume_per_day": args.volume_per_day,
                "operating_days_per_month": args.operating_days,
                "manual_minutes_per_unit": args.manual_minutes,
                "target_minutes_per_unit": args.target_minutes,
                "wage_per_hour": args.wage_per_hour,
                "currency": args.currency,
                "failure_rate": args.failure_rate,
                "cost_per_failure": args.cost_per_failure,
                "failure_reduction": args.failure_reduction,
                "haircut": args.haircut, "pilot_cost": args.pilot_cost}
        data = {k: v for k, v in data.items() if v not in (None, "")}
    if args.no_fetch:
        data["fetch_website"] = False
    if args.no_research:
        data["research"] = False
    try:
        report = process_request(data)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.narrative or args.gemini:
        report["narrative"] = model_narrative(report)

    if args.json:
        output = json.dumps(report, indent=2)
    else:
        output = render_markdown(report)
        if "narrative" in report:
            n = report["narrative"]
            output += (f"\n## Narrative ({n['provider']})\n\n{n['text']}\n")

    print(output)
    if args.out:
        Path(args.out).write_text(output + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
