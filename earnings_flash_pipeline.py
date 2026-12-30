#!/usr/bin/env python3
"""
Sell-Side Real-Time Earnings Flash Pipeline (v4 — Step 2 Upgrade)
=================================================================
Upgrades over v3:
  1. Auto-detect `company_name` & `ticker` straight from Page 1 of the PDF (zero manual typing).
  2. Deterministic signed exceptional items: `signed_exc = pbt - pbt_before_exceptional`
     so one-time LOSSES (e.g., TCS ₹668 Cr charge) are ADDED BACK to Adj. PAT, and GAINS subtracted.
  3. Smart materiality filter: yellow WARN for exceptional items only fires when
     |exceptional| > max(₹5 Cr, 1% of |PBT pre-exc.|) — silencing tiny noise like ₹2 Cr on HUL.
  4. Native `coverage.csv` & `history.csv` loaders (replaces manual JSON files; ready for Nifty 50/500).
  5. Dedicated BFSI (Bank / NBFC) P&L template: Interest Income, Interest Expended, NII, Other Income,
     Operating Expenses, PPOP, Provisions, PBT, Tax, PAT, GNPA %, NNPA %.
"""

from __future__ import annotations

import argparse
import csv
import html
import io
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple


DEFAULT_MODEL = "gemini-3.5-flash-lite"


# ---------------------------------------------------------------------------
# CSV Loaders (coverage.csv & history.csv)
# ---------------------------------------------------------------------------

def load_coverage_csv(path: str = "coverage.csv") -> Dict[str, Dict[str, Any]]:
    """Loads ticker -> {company_name, sector_type ('NORMAL'|'BFSI'), prefer_consolidated}."""
    out: Dict[str, Dict[str, Any]] = {}
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            t = (row.get("ticker") or "").strip().upper()
            if not t:
                continue
            out[t] = {
                "company_name": (row.get("company_name") or t).strip(),
                "sector_type": (row.get("sector_type") or "NORMAL").strip().upper(),
                "prefer_consolidated": (row.get("prefer_consolidated") or "true").strip().lower() == "true",
            }
    return out


def load_history_csv(path: str = "history.csv") -> Dict[str, Dict[str, Optional[float]]]:
    """Loads ticker -> {prev_year_revenue_cr, prev_quarter_revenue_cr, est_*}."""
    def _num(val: Any) -> Optional[float]:
        s = str(val or "").strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None

    out: Dict[str, Dict[str, Optional[float]]] = {}
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            t = (row.get("ticker") or "").strip().upper()
            if not t:
                continue
            out[t] = {
                "quarter_label": (row.get("quarter_label") or "").strip().upper(),
                "prev_year_revenue_cr": _num(row.get("prev_year_revenue_cr")),
                "prev_quarter_revenue_cr": _num(row.get("prev_quarter_revenue_cr")),
                "revenue": _num(row.get("est_revenue_cr")),
                "ebitda": _num(row.get("est_ebitda_cr")),
                "ebitda_margin_pct": _num(row.get("est_ebitda_margin_pct")),
                "pat": _num(row.get("est_pat_cr")),
            }
    return out


# ---------------------------------------------------------------------------
# Data Models — NORMAL (Corporate) & BFSI (Bank / NBFC)
# ---------------------------------------------------------------------------

@dataclass
class PeriodMetrics:
    """Standardized corporate P&L figures in INR Crores."""
    label: str
    revenue: float
    other_income: float
    total_income: float
    expenses_ex_da_fin: float
    depreciation: float
    finance_cost: float
    total_expenses: float
    pbt_before_exceptional: float
    exceptional_items: float       # Raw extracted field (kept for reference)
    pbt: float
    tax: float
    pat: float
    share_of_associates_jv: float = 0.0  # Consolidated: +/- share of profit/(loss) of associates & JVs
    nci: float = 0.0                     # Consolidated Non-Controlling Interest (profit = +, loss in brackets = -)
    regulatory_deferral: float = 0.0     # Power Utilities (Ind AS 114): net movement in regulatory deferral balances
    jv_placement: str = "above_pbt"      # "above_pbt" (Bajaj Auto/Grasim/ONGC/NTPC) or "below_tax" (Sun Pharma)

    @property
    def ebitda(self) -> float:
        return round(self.revenue - self.expenses_ex_da_fin, 2)

    @property
    def ebitda_margin_pct(self) -> float:
        return round((self.ebitda / self.revenue) * 100.0, 2) if self.revenue else 0.0

    @property
    def pat_margin_pct(self) -> float:
        return round((self.pat / self.revenue) * 100.0, 2) if self.revenue else 0.0

    @property
    def effective_tax_rate_pct(self) -> float:
        return round((self.tax / self.pbt) * 100.0, 1) if self.pbt > 0 else 0.0

    @property
    def signed_exceptional(self) -> float:
        """
        True signed P&L impact of exceptional items:
          POSITIVE (+) = exceptional GAIN (increased PBT)
          NEGATIVE (-) = exceptional LOSS/CHARGE (reduced PBT)
        Derived directly from `pbt - pbt_before_exceptional` so filings printing
        "Less: Exceptional items 668" without a minus sign are NEVER inverted.
        """
        diff = round(self.pbt - self.pbt_before_exceptional, 2)
        if abs(diff) > 0.01:
            return diff
        return round(self.exceptional_items, 2)

    @property
    def adj_pat_proxy(self) -> float:
        """Removes signed exceptional item: adds back losses (-668 -> +668), subtracts gains (+18 -> -18)."""
        return round(self.pat - self.signed_exceptional, 2)


@dataclass
class BFSIPeriodMetrics:
    """Standardized Bank / NBFC P&L figures in INR Crores."""
    label: str
    interest_income: float
    interest_expended: float
    other_income: float
    operating_expenses: float
    ppop: float                    # Pre-provision operating profit
    provisions: float
    pbt: float
    tax: float
    pat: float
    gnpa_pct: float = 0.0
    nnpa_pct: float = 0.0
    share_of_associates_jv: float = 0.0  # NBFC Consolidated share of associates/JVs
    exceptional_items: float = 0.0       # NBFC exceptional gain (+) / charge (-)

    @property
    def nii(self) -> float:
        return round(self.interest_income - self.interest_expended, 2)

    @property
    def cost_to_income_pct(self) -> float:
        denom = self.nii + self.other_income
        return round((self.operating_expenses / denom) * 100.0, 2) if denom > 0 else 0.0

    @property
    def effective_tax_rate_pct(self) -> float:
        return round((self.tax / self.pbt) * 100.0, 1) if self.pbt > 0 else 0.0


@dataclass
class ExtractedFiling:
    ticker: str
    company_name: str
    quarter_label: str
    entity_type: str
    raw_unit: str
    source_page: int
    current: PeriodMetrics
    prev_quarter: PeriodMetrics
    prev_year: PeriodMetrics
    footnotes_text: str
    source_url: str = ""
    sector_type: str = "NORMAL"


@dataclass
class BFSIExtractedFiling:
    ticker: str
    company_name: str
    quarter_label: str
    entity_type: str
    raw_unit: str
    source_page: int
    current: BFSIPeriodMetrics
    prev_quarter: BFSIPeriodMetrics
    prev_year: BFSIPeriodMetrics
    footnotes_text: str
    source_url: str = ""
    sector_type: str = "BFSI"


@dataclass
class ValidationCheck:
    name: str
    passed: bool
    severity: str                  # "PASS" | "WARN" | "FAIL"
    detail: str


@dataclass
class DeltaRow:
    metric: str
    unit: str                      # "₹ Cr" | "%"
    actual: float
    yoy_prev: float
    qoq_prev: float
    yoy_delta: float
    qoq_delta: float
    estimate: Optional[float] = None
    vs_est_val: Optional[float] = None
    verdict: str = ""
    row_style: str = "normal"      # "normal" | "bold" | "highlight" | "sub"


@dataclass
class FlashOutput:
    ticker: str
    company_name: str
    quarter_label: str
    entity_type: str
    generated_at: str
    elapsed_ms: int
    confidence_badge: str          # "GREEN" | "YELLOW" | "RED"
    sector_type: str = "NORMAL"
    checks: List[ValidationCheck] = field(default_factory=list)
    deltas: List[DeltaRow] = field(default_factory=list)
    commentary_bullets: List[str] = field(default_factory=list)
    flags: List[str] = field(default_factory=list)
    source_url: str = ""
    source_page: int = 1


# ---------------------------------------------------------------------------
# Helpers: Retry Logic, Indian Number & Unit Normalization
# ---------------------------------------------------------------------------

UNIT_TO_CRORE_FACTOR = {
    "crore": 1.0, "crores": 1.0, "cr": 1.0,
    "million": 0.1, "millions": 0.1, "mn": 0.1,
    "lakh": 0.01, "lakhs": 0.01, "lac": 0.01, "lacs": 0.01,
    "thousand": 0.0001, "thousands": 0.0001,
}


def call_with_retry(fn: Callable[[], Any], max_attempts: int = 3, base_delay: float = 2.5) -> Any:
    last_exc: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            msg = str(exc)
            transient = any(tok in msg for tok in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "timed out"))
            if not transient or attempt == max_attempts:
                raise
            wait_s = base_delay * (2 ** (attempt - 1))
            print(f"  [retry {attempt}/{max_attempts - 1}] Transient API spike — waiting {wait_s:.1f}s...")
            time.sleep(wait_s)
            last_exc = exc
    raise last_exc  # type: ignore[misc]


def parse_indian_number(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return 0.0
    s = str(value).strip()
    if s.upper() in {"", "-", "--", "—", "–", "NIL", "NA", "N/A", "*"}:
        return 0.0
    is_negative = s.startswith("(") and s.endswith(")")
    cleaned = re.sub(r"[(),\s₹$%]", "", s)
    if cleaned.startswith("-"):
        is_negative = True
        cleaned = cleaned[1:]
    num = float(cleaned)
    return -num if is_negative else num


def detect_unit_multiplier(raw_unit: str) -> Tuple[str, float]:
    key = re.sub(r"[^a-z]", "", raw_unit.lower())
    for token, factor in UNIT_TO_CRORE_FACTOR.items():
        if token in key:
            return token, factor
    raise ValueError(f"Unrecognized unit string in filing header: '{raw_unit}'")


def scale_period(p: PeriodMetrics, factor: float) -> PeriodMetrics:
    def sc(x: float) -> float:
        return round(x * factor, 2)
    return PeriodMetrics(
        label=p.label,
        revenue=sc(p.revenue), other_income=sc(p.other_income), total_income=sc(p.total_income),
        expenses_ex_da_fin=sc(p.expenses_ex_da_fin), depreciation=sc(p.depreciation),
        finance_cost=sc(p.finance_cost), total_expenses=sc(p.total_expenses),
        pbt_before_exceptional=sc(p.pbt_before_exceptional), exceptional_items=sc(p.exceptional_items),
        pbt=sc(p.pbt), tax=sc(p.tax), pat=sc(p.pat),
        share_of_associates_jv=sc(p.share_of_associates_jv),
        nci=sc(p.nci),
        regulatory_deferral=sc(p.regulatory_deferral),
        jv_placement=p.jv_placement,
    )


def scale_bfsi_period(p: BFSIPeriodMetrics, factor: float) -> BFSIPeriodMetrics:
    def sc(x: float) -> float:
        return round(x * factor, 2)
    return BFSIPeriodMetrics(
        label=p.label,
        interest_income=sc(p.interest_income), interest_expended=sc(p.interest_expended),
        other_income=sc(p.other_income), operating_expenses=sc(p.operating_expenses),
        ppop=sc(p.ppop), provisions=sc(p.provisions),
        pbt=sc(p.pbt), tax=sc(p.tax), pat=sc(p.pat),
        gnpa_pct=p.gnpa_pct, nnpa_pct=p.nnpa_pct,
        share_of_associates_jv=sc(p.share_of_associates_jv),
        exceptional_items=sc(p.exceptional_items),
    )


# ---------------------------------------------------------------------------
# Stage 1: Page-Sniper + Header Auto-Detection
# ---------------------------------------------------------------------------

def detect_available_bases(pdf_path: str) -> Dict[str, bool]:
    """Fast pypdf heading scan (0 Gemini calls) checking if Consolidated / Standalone statements exist."""
    has_cons = False
    has_stand = False
    try:
        from pypdf import PdfReader
        reader = PdfReader(pdf_path)
        for page in reader.pages:
            txt = (page.extract_text() or "").lower()
            if "consolidated" in txt and ("financial results" in txt or "profit and loss" in txt or "profit & loss" in txt or "statement of profit" in txt):
                has_cons = True
            if "standalone" in txt and ("financial results" in txt or "profit and loss" in txt or "profit & loss" in txt or "statement of profit" in txt):
                has_stand = True
            if has_cons and has_stand:
                break
    except Exception:
        pass
    return {"has_consolidated": has_cons, "has_standalone": has_stand}


def extract_cover_text(pdf_path: str) -> str:
    """Extracts text from Page 1 (cover letter) for zero-typing Company/Ticker detection."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(pdf_path)
        return (reader.pages[0].extract_text() or "")[:2500] if reader.pages else ""
    except Exception:
        return ""


def locate_pl_pages(pdf_path: str, prefer_consolidated: bool = True, sector_type: str = "NORMAL") -> List[int]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError("Install pypdf (`pip install pypdf`) for local PDF page-sniping.") from exc

    reader = PdfReader(pdf_path)
    target_word = "consolidated" if prefer_consolidated else "standalone"
    hits: List[Tuple[int, int]] = []

    for idx, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").lower()
        score = 0
        if target_word in txt:
            score += 3
        if "statement of" in txt and "financial results" in txt:
            score += 3
        if sector_type == "BFSI":
            if "interest earned" in txt or "interest income" in txt:
                score += 3
            if "provisions" in txt or "operating profit" in txt:
                score += 2
        else:
            if "revenue from operations" in txt:
                score += 2
            if "profit before tax" in txt or "profit for the period" in txt:
                score += 2
        if score >= 5:
            hits.append((score, idx))

    if not hits:
        return [1, 2, 3, 4]
    hits.sort(key=lambda x: (-x[0], x[1]))
    return [page_no for _, page_no in hits[:2]]


# ---------------------------------------------------------------------------
# Stage 2: Vision Extraction Prompts (NORMAL & BFSI)
# ---------------------------------------------------------------------------

EXTRACTION_PROMPT = """You are a strict financial table extractor for Indian SEBI Regulation 33 filings.
Inspect the attached image of the financial results table (and optional cover text) and return ONLY valid JSON:
{
  "company_name": "Full company name printed in filing header",
  "ticker": "NSE Trading Symbol printed in cover letter (uppercase, no spaces; empty string if not shown)",
  "entity_type": "Consolidated" | "Standalone",
  "raw_unit": "Lakhs" | "Crores" | "Millions" | "Thousands",
  "quarter_label": "Q2 FY27",
  "current": {
    "label": "3M ended Sep 30, 2026",
    "revenue": 0.0,
    "other_income": 0.0,
    "total_income": 0.0,
    "expenses_ex_da_fin": 0.0,
    "depreciation": 0.0,
    "finance_cost": 0.0,
    "total_expenses": 0.0,
    "share_of_associates_jv": 0.0,
    "jv_placement": "above_pbt",
    "pbt_before_exceptional": 0.0,
    "exceptional_items": 0.0,
    "pbt": 0.0,
    "tax": 0.0,
    "regulatory_deferral": 0.0,
    "nci": 0.0,
    "pat": 0.0
  },
  "prev_quarter": { ... same fields ... },
  "prev_year": { ... same fields ... },
  "footnotes_text": "Verbatim key notes relevant to revenue, margins, exceptional items, tax, or segments."
}
Rules:
- Do NOT convert units. Report raw numbers exactly as printed and state raw_unit verbatim from the header.
- Do NOT mentally add or subtract rows! Leave `expenses_ex_da_fin` as 0.0 (Python computes it from total_expenses - depreciation - finance_cost).
- If "Revenue from operations" is split into sub-rows (e.g., Sale of products / Sale of services / Other operating revenue) with NO printed subtotal row, set `revenue` to 0.0 (Python computes it from total_income - other_income). Do NOT mentally sum those sub-rows!
- **EBITDA-first / Telecom P&L rule (e.g., Bharti Airtel):** If the printed `Expenses` subtotal EXCLUDES Depreciation/Amortisation and Finance Costs (because D&A and Finance Costs are printed BELOW `Profit before D&A, finance costs, tax`), set `total_expenses = operating_expenses_subtotal + depreciation + finance_cost`. Never leave D&A or Finance Costs outside `total_expenses`.
- **Associates / JV placement rule:** Extract signed "Share of profit/(loss) of associates and joint ventures" into `share_of_associates_jv` (loss in brackets = negative). Set `jv_placement` to `"above_pbt"` if it sits between Total Expenses and PBT pre-exc (e.g., Bajaj Auto, Grasim, ONGC, NTPC), or `"below_tax"` if it sits BELOW Tax Expense (e.g., Sun Pharma). If there is NO exceptional items row (e.g., NTPC), map Profit BEFORE tax (including JV) to BOTH `pbt_before_exceptional` and `pbt` so JV is never mistaken for an exceptional gain.
- **Split Exceptional Tax rule (e.g., Sun Pharma):** If tax is split into regular `Tax expense` plus `Tax expense/(credit) — Exceptional`, sum BOTH lines into `tax` (preserve negative tax credits).
- **Power Utilities (Ind AS 114, e.g., NTPC, Power Grid):** If there is a "Net movement in regulatory deferral account balances (net of tax)" line between Tax and PAT, extract its signed value into `regulatory_deferral` (otherwise 0.0).
- For `pat` on Consolidated filings, prefer "Profit attributable to owners of the parent/company" when printed (standard for EPS & consensus); otherwise use "Profit for the period".
- If a Consolidated filing has a "Non-controlling interests" (minority interest) profit/(loss) line between Profit for the period and Profit attributable to owners, extract its signed value into `nci` (loss in brackets = negative, e.g. -169.71; profit = positive). Otherwise set `nci` to 0.0.
- Focus 100% on copying each printed digit EXACTLY (watch closely for 6 vs 3, 8 vs 3, 5 vs 6, and negative brackets).
- Represent bracketed negative numbers (e.g. (12.50)) as negative floats (-12.50).
- Set missing/NIL/dash items to 0.0.
"""

BFSI_EXTRACTION_PROMPT = """You are a strict financial table extractor for Indian Bank / NBFC SEBI Regulation 33 filings.
Inspect the attached image of the financial results table (and optional cover text) and return ONLY valid JSON:
{
  "company_name": "Full bank/NBFC name printed in filing header",
  "ticker": "NSE Trading Symbol printed in cover letter (uppercase, no spaces; empty string if not shown)",
  "entity_type": "Standalone" | "Consolidated",
  "raw_unit": "Lakhs" | "Crores" | "Millions" | "Thousands",
  "quarter_label": "Q2 FY27",
  "current": {
    "label": "3M ended Sep 30, 2026",
    "interest_income": 0.0,
    "interest_expended": 0.0,
    "other_income": 0.0,
    "total_income": 0.0,
    "operating_expenses": 0.0,
    "total_expenses": 0.0,
    "ppop": 0.0,
    "provisions": 0.0,
    "pbt": 0.0,
    "tax": 0.0,
    "pat": 0.0,
    "share_of_associates_jv": 0.0,
    "exceptional_items": 0.0,
    "gnpa_pct": 0.0,
    "nnpa_pct": 0.0
  },
  "prev_quarter": { ... same fields ... },
  "prev_year": { ... same fields ... },
  "footnotes_text": "Verbatim key notes relevant to NIM, asset quality, slippages, provisions, or tax."
}
Rules:
- Do NOT convert units. Report raw numbers exactly as printed and state raw_unit verbatim from the header.
- Focus 100% on copying each printed digit EXACTLY (watch closely for 6 vs 3, 8 vs 3, 5 vs 6, and negative brackets).
- **NBFC Ind AS rule (e.g., Bajaj Finance, Jio Financial, Shriram Finance):** NBFCs bundle Finance Costs AND Impairment on financial instruments inside Total Expenses and do NOT print a PPOP row. Put Finance Costs into `interest_expended`, Impairment on financial instruments into `provisions`, and copy the printed `Total income` into `total_income` and printed `Total expenses` into `total_expenses` — leave `other_income`, `operating_expenses`, and `ppop` as 0.0! Python will compute `other_income = total_income - interest_income`, `operating_expenses = total_expenses - interest_expended - provisions`, and `ppop = nii + other_income - operating_expenses` with zero AI mental math! For RBI Banks (which have NO Total expenses row), leave `total_income`/`total_expenses` as 0.0 and copy `other_income`, `operating_expenses`, and `ppop` directly as printed. Extract signed `share_of_associates_jv` and `exceptional_items` (charge = negative, gain = positive) if printed.
- For `gnpa_pct` and `nnpa_pct`, report as percentage numbers (e.g. 1.32 for 1.32%). Set 0.0 if not shown on this page.
- Set missing/NIL/dash items to 0.0.
"""


def infer_indian_fy_quarter(label_or_text: str) -> str:
    """Deterministically infer Indian FY quarter (e.g. 'Q1 FY26') from a period-end date string."""
    if not label_or_text:
        return ""
    s = label_or_text.lower()
    month_map = {
        "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
        "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
        "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
        "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    }
    m = None
    # Match "June 30, 2025" or "30 September 2025" or "Sep 30, 2026"
    pat1 = re.search(r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2},?\s+(20\d{2})\b", s)
    pat2 = re.search(r"\b\d{1,2}\s+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(20\d{2})\b", s)
    pat3 = re.search(r"\b(30|31)[./-](0?[1-9]|1[0-2])[./-](20\d{2})\b", s)
    if pat1:
        month, year = month_map[pat1.group(1)], int(pat1.group(2))
    elif pat2:
        month, year = month_map[pat2.group(1)], int(pat2.group(2))
    elif pat3:
        month, year = int(pat3.group(2)), int(pat3.group(3))
    else:
        return ""
    if 4 <= month <= 6:
        q, fy = "Q1", year + 1
    elif 7 <= month <= 9:
        q, fy = "Q2", year + 1
    elif 10 <= month <= 12:
        q, fy = "Q3", year + 1
    else:
        q, fy = "Q4", year
    return f"{q} FY{str(fy)[-2:]}"


def _parse_normal_period(d: Dict[str, Any]) -> PeriodMetrics:
    rev = parse_indian_number(d.get("revenue"))
    oi = parse_indian_number(d.get("other_income"))
    tot_inc = parse_indian_number(d.get("total_income"))
    if rev == 0.0 and tot_inc > 0.0:
        rev = round(tot_inc - oi, 2)
    tot_exp = parse_indian_number(d.get("total_expenses"))
    dep = parse_indian_number(d.get("depreciation"))
    fin = parse_indian_number(d.get("finance_cost"))
    return PeriodMetrics(
        label=str(d.get("label", "")),
        revenue=rev,
        other_income=oi,
        total_income=tot_inc,
        expenses_ex_da_fin=round(tot_exp - dep - fin, 2),
        depreciation=dep,
        finance_cost=fin,
        total_expenses=tot_exp,
        pbt_before_exceptional=parse_indian_number(d.get("pbt_before_exceptional")),
        exceptional_items=parse_indian_number(d.get("exceptional_items")),
        pbt=parse_indian_number(d.get("pbt")),
        tax=parse_indian_number(d.get("tax")),
        pat=parse_indian_number(d.get("pat")),
        share_of_associates_jv=parse_indian_number(d.get("share_of_associates_jv")),
        nci=parse_indian_number(d.get("nci")),
        regulatory_deferral=parse_indian_number(d.get("regulatory_deferral")),
        jv_placement=str(d.get("jv_placement", "above_pbt")).strip().lower() or "above_pbt",
    )


def _parse_bfsi_period(d: Dict[str, Any]) -> BFSIPeriodMetrics:
    int_inc = parse_indian_number(d.get("interest_income"))
    int_exp = parse_indian_number(d.get("interest_expended"))
    oi = parse_indian_number(d.get("other_income"))
    tot_inc = parse_indian_number(d.get("total_income"))
    if oi == 0.0 and tot_inc > 0.0:
        oi = round(tot_inc - int_inc, 2)
    opex = parse_indian_number(d.get("operating_expenses"))
    tot_exp = parse_indian_number(d.get("total_expenses"))
    prov = parse_indian_number(d.get("provisions"))
    if tot_exp > 0.0 and opex == 0.0:
        opex = round(tot_exp - int_exp - prov, 2)
    ppop = parse_indian_number(d.get("ppop"))
    if ppop == 0.0 and (int_inc > 0 or oi > 0):
        ppop = round((int_inc - int_exp) + oi - opex, 2)
    return BFSIPeriodMetrics(
        label=str(d.get("label", "")),
        interest_income=int_inc,
        interest_expended=int_exp,
        other_income=oi,
        operating_expenses=opex,
        ppop=ppop,
        provisions=parse_indian_number(d.get("provisions")),
        pbt=parse_indian_number(d.get("pbt")),
        tax=parse_indian_number(d.get("tax")),
        pat=parse_indian_number(d.get("pat")),
        gnpa_pct=parse_indian_number(d.get("gnpa_pct")),
        nnpa_pct=parse_indian_number(d.get("nnpa_pct")),
        share_of_associates_jv=parse_indian_number(d.get("share_of_associates_jv")),
        exceptional_items=parse_indian_number(d.get("exceptional_items")),
    )


def extract_with_gemini_vision(
    pdf_path: str,
    ticker: str = "",
    company_name: str = "",
    page_numbers: Optional[List[int]] = None,
    model: str = DEFAULT_MODEL,
    sector_type: str = "NORMAL",
    scale: float = 3.0,
    verify_note: str = "",
) -> Any:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Set GEMINI_API_KEY environment variable for live PDF extraction.")

    import pypdfium2 as pdfium
    from google import genai
    from google.genai import types

    cover_txt = extract_cover_text(pdf_path)
    prompt = BFSI_EXTRACTION_PROMPT if sector_type == "BFSI" else EXTRACTION_PROMPT
    if cover_txt:
        prompt += f"\n\nCOVER LETTER TEXT (Page 1, for company_name & ticker detection):\n{cover_txt}"
    if verify_note:
        prompt += f"\n\n{verify_note}"

    pdf = pdfium.PdfDocument(pdf_path)
    pages = page_numbers or locate_pl_pages(pdf_path, prefer_consolidated=(sector_type != "BFSI"), sector_type=sector_type)
    parts: List[Any] = [prompt]
    for pno in pages:
        if 1 <= pno <= len(pdf):
            bmp = pdf[pno - 1].render(scale=scale)
            buf = io.BytesIO()
            bmp.to_pil().save(buf, format="PNG")
            parts.append(types.Part.from_bytes(data=buf.getvalue(), mime_type="image/png"))

    client = genai.Client(api_key=api_key)
    response = call_with_retry(
        lambda: client.models.generate_content(
            model=model,
            contents=parts,
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.0),
        ),
        max_attempts=3,
        base_delay=2.5,
    )
    data = json.loads(response.text)

    det_ticker = (ticker or data.get("ticker") or "UNKNOWN").strip().upper()
    det_company = (company_name or data.get("company_name") or det_ticker).strip()

    raw_q = str(data.get("quarter_label", "Unknown Quarter"))
    det_q = (
        infer_indian_fy_quarter(str(data.get("current", {}).get("label", "")))
        or infer_indian_fy_quarter(raw_q)
    )
    if not det_q and pages:
        try:
            with fitz.open(pdf_path) as _doc:
                _hdr_txt = _doc[pages[0] - 1].get_text("text")[:1500]
            det_q = infer_indian_fy_quarter(_hdr_txt)
        except Exception:
            det_q = ""
    det_q = det_q or raw_q

    if sector_type == "BFSI":
        return BFSIExtractedFiling(
            ticker=det_ticker, company_name=det_company,
            quarter_label=det_q,
            entity_type=str(data.get("entity_type", "Standalone")),
            raw_unit=str(data.get("raw_unit", "Crores")),
            source_page=pages[0] if pages else 1,
            current=_parse_bfsi_period(data["current"]),
            prev_quarter=_parse_bfsi_period(data["prev_quarter"]),
            prev_year=_parse_bfsi_period(data["prev_year"]),
            footnotes_text=str(data.get("footnotes_text", "")),
        )

    return ExtractedFiling(
        ticker=det_ticker, company_name=det_company,
        quarter_label=det_q,
        entity_type=str(data.get("entity_type", "Consolidated")),
        raw_unit=str(data.get("raw_unit", "Crores")),
        source_page=pages[0] if pages else 1,
        current=_parse_normal_period(data["current"]),
        prev_quarter=_parse_normal_period(data["prev_quarter"]),
        prev_year=_parse_normal_period(data["prev_year"]),
        footnotes_text=str(data.get("footnotes_text", "")),
    )


# ---------------------------------------------------------------------------
# Stage 3: Accounting Proof Firewall & Delta Engine (NORMAL + BFSI)
# ---------------------------------------------------------------------------

def run_accounting_firewall(
    filing: ExtractedFiling,
    historical_db: Optional[Dict[str, Optional[float]]] = None,
    require_consolidated: bool = True,
    tolerance_cr: float = 1.5,
) -> Tuple[List[ValidationCheck], List[str]]:
    checks: List[ValidationCheck] = []
    flags: List[str] = []

    if require_consolidated:
        ok = filing.entity_type.lower() == "consolidated"
        checks.append(ValidationCheck(
            "Entity Lock (Consolidated)", ok, "PASS" if ok else "FAIL",
            f"Detected '{filing.entity_type}' table (expected 'Consolidated').",
        ))

    for col_name, p in [("Current", filing.current), ("QoQ", filing.prev_quarter), ("YoY", filing.prev_year)]:
        d_inc = abs((p.revenue + p.other_income) - p.total_income)
        checks.append(ValidationCheck(
            f"Vertical Math: Total Income ({col_name})", d_inc <= tolerance_cr,
            "PASS" if d_inc <= tolerance_cr else "FAIL",
            f"Rev+OI={p.revenue + p.other_income:.2f} vs Printed={p.total_income:.2f} (diff={d_inc:.2f} Cr)",
        ))
        jv_above = p.share_of_associates_jv if p.jv_placement != "below_tax" else 0.0
        jv_below = p.share_of_associates_jv if p.jv_placement == "below_tax" else 0.0
        calc_pbt_pre = p.total_income - p.total_expenses + jv_above
        d_pbt_pre = abs(calc_pbt_pre - p.pbt_before_exceptional)
        detail_expr = (
            f"Inc-Exp+JV/Assoc={calc_pbt_pre:.2f} vs Printed={p.pbt_before_exceptional:.2f} (diff={d_pbt_pre:.2f} Cr)"
            if abs(jv_above) > 0.001
            else f"Inc-Exp={calc_pbt_pre:.2f} vs Printed={p.pbt_before_exceptional:.2f} (diff={d_pbt_pre:.2f} Cr)"
        )
        checks.append(ValidationCheck(
            f"Vertical Math: PBT pre-exc ({col_name})", d_pbt_pre <= tolerance_cr,
            "PASS" if d_pbt_pre <= tolerance_cr else "FAIL",
            detail_expr,
        ))
        calc_pat = p.pbt - p.tax + jv_below + p.regulatory_deferral - p.nci
        d_pat = abs(calc_pat - p.pat)
        pat_parts = ["PBT", "-Tax"]
        if abs(jv_below) > 0.001:
            pat_parts.append("+JV/Assoc")
        if abs(p.regulatory_deferral) > 0.001:
            pat_parts.append("+RegDef")
        if abs(p.nci) > 0.001:
            pat_parts.append("-NCI")
        pat_detail = f"{''.join(pat_parts)}={calc_pat:.2f} vs Printed={p.pat:.2f} (diff={d_pat:.2f} Cr)"
        checks.append(ValidationCheck(
            f"Vertical Math: PAT ({col_name})", d_pat <= tolerance_cr,
            "PASS" if d_pat <= tolerance_cr else "FAIL",
            pat_detail,
        ))

    if filing.prev_year.revenue > 0:
        ratio = filing.current.revenue / filing.prev_year.revenue
        ok_mag = 0.2 <= ratio <= 5.0
        checks.append(ValidationCheck(
            "Unit & Magnitude Lock (YoY Rev Ratio)", ok_mag, "PASS" if ok_mag else "FAIL",
            f"Current/YoY Rev ratio = {ratio:.2f}x (expected 0.2x–5.0x).",
        ))

    if historical_db:
        db_yoy = historical_db.get("prev_year_revenue_cr")
        if db_yoy and db_yoy > 0:
            pct = abs(filing.prev_year.revenue - db_yoy) / db_yoy * 100.0
            ok_a = pct <= 1.0
            checks.append(ValidationCheck(
                "Historical Anchor: YoY Revenue vs DB", ok_a, "PASS" if ok_a else "FAIL",
                f"PDF YoY={filing.prev_year.revenue:.2f} Cr vs DB={db_yoy:.2f} Cr (diff={pct:.2f}%).",
            ))
            if not ok_a:
                flags.append("Prior-year revenue mismatch vs DB — check for unit scaling error, column shift, or restatement.")
        db_qoq = historical_db.get("prev_quarter_revenue_cr")
        if db_qoq and db_qoq > 0:
            pct_q = abs(filing.prev_quarter.revenue - db_qoq) / db_qoq * 100.0
            ok_q = pct_q <= 1.0
            checks.append(ValidationCheck(
                "Historical Anchor: QoQ Revenue vs DB", ok_q, "PASS" if ok_q else "FAIL",
                f"PDF QoQ={filing.prev_quarter.revenue:.2f} Cr vs DB={db_qoq:.2f} Cr (diff={pct_q:.2f}%).",
            ))

    # Smart Materiality Filter for Exceptional Items (no more ₹2 Cr alerts on mega-caps!)
    exc = filing.current.signed_exceptional
    mat_threshold = max(5.0, 0.01 * abs(filing.current.pbt_before_exceptional))
    if abs(exc) >= mat_threshold:
        kind = "gain" if exc > 0 else "charge/loss"
        checks.append(ValidationCheck(
            "Material Exceptional Item Check", True, "WARN",
            f"Material exceptional {kind} of ₹{abs(exc):.2f} Cr (threshold: ₹{mat_threshold:.2f} Cr).",
        ))
        flags.append(f"Material exceptional {kind} of ₹{abs(exc):.2f} Cr impacts headline PAT — Adj. PAT {'removes' if exc > 0 else 'adds back'} this item (verify footnote).")

    if filing.current.pbt > 0:
        etr = filing.current.effective_tax_rate_pct
        if etr < 12.0 or etr > 35.0:
            checks.append(ValidationCheck(
                "Effective Tax Rate Anomaly", True, "WARN",
                f"Effective tax rate is {etr:.1f}% (outside typical 12%–35% band).",
            ))
            flags.append(f"Unusual effective tax rate ({etr:.1f}%) — check deferred tax note.")

    return checks, flags


def run_bfsi_firewall(
    filing: BFSIExtractedFiling,
    historical_db: Optional[Dict[str, Optional[float]]] = None,
    tolerance_cr: float = 2.0,
) -> Tuple[List[ValidationCheck], List[str]]:
    checks: List[ValidationCheck] = []
    flags: List[str] = []

    for col_name, p in [("Current", filing.current), ("QoQ", filing.prev_quarter), ("YoY", filing.prev_year)]:
        d_ppop = abs((p.nii + p.other_income - p.operating_expenses) - p.ppop)
        checks.append(ValidationCheck(
            f"Vertical Math: PPOP ({col_name})", d_ppop <= tolerance_cr,
            "PASS" if d_ppop <= tolerance_cr else "FAIL",
            f"NII+OI-OpEx={p.nii + p.other_income - p.operating_expenses:.2f} vs Printed={p.ppop:.2f} (diff={d_ppop:.2f} Cr)",
        ))
        calc_pbt = p.ppop - p.provisions + p.share_of_associates_jv + p.exceptional_items
        d_pbt = abs(calc_pbt - p.pbt)
        parts = ["PPOP", "-Prov"]
        if abs(p.share_of_associates_jv) > 0.001:
            parts.append("+JV/Assoc")
        if abs(p.exceptional_items) > 0.001:
            parts.append("+Exc")
        checks.append(ValidationCheck(
            f"Vertical Math: PBT ({col_name})", d_pbt <= tolerance_cr,
            "PASS" if d_pbt <= tolerance_cr else "FAIL",
            f"{''.join(parts)}={calc_pbt:.2f} vs Printed={p.pbt:.2f} (diff={d_pbt:.2f} Cr)",
        ))
        d_pat = abs((p.pbt - p.tax) - p.pat)
        checks.append(ValidationCheck(
            f"Vertical Math: PAT ({col_name})", d_pat <= tolerance_cr,
            "PASS" if d_pat <= tolerance_cr else "FAIL",
            f"PBT-Tax={p.pbt - p.tax:.2f} vs Printed={p.pat:.2f} (diff={d_pat:.2f} Cr)",
        ))

    if filing.prev_year.nii > 0:
        ratio = filing.current.nii / filing.prev_year.nii
        ok = 0.2 <= ratio <= 5.0
        checks.append(ValidationCheck(
            "Unit & Magnitude Lock (YoY NII Ratio)", ok, "PASS" if ok else "FAIL",
            f"Current/YoY NII ratio = {ratio:.2f}x (expected 0.2x–5.0x).",
        ))

    if filing.current.gnpa_pct > 0 and filing.prev_quarter.gnpa_pct > 0:
        jump_bps = (filing.current.gnpa_pct - filing.prev_quarter.gnpa_pct) * 100
        if jump_bps >= 25:
            checks.append(ValidationCheck(
                "Asset Quality Alert (GNPA QoQ)", True, "WARN",
                f"GNPA jumped {jump_bps:+.0f} bps QoQ ({filing.prev_quarter.gnpa_pct:.2f}% → {filing.current.gnpa_pct:.2f}%).",
            ))
            flags.append(f"GNPA rose {jump_bps:+.0f} bps QoQ — check slippages and write-off note.")

    return checks, flags


def compute_deltas(filing: ExtractedFiling, estimates: Optional[Dict[str, Optional[float]]] = None) -> List[DeltaRow]:
    c, q, y = filing.current, filing.prev_quarter, filing.prev_year
    est = estimates or {}

    def pct(n: float, o: float) -> float:
        return round(((n - o) / abs(o)) * 100.0, 1) if o else 0.0

    def bps(n: float, o: float) -> float:
        return round((n - o) * 100.0, 0)

    def bm(act: float, e: Optional[float], is_pct: bool = False) -> Tuple[Optional[float], str]:
        if e is None or e == 0:
            return None, ""
        if is_pct:
            d = round((act - e) * 100.0, 0)
            tag = "Beat" if d >= 30 else ("Miss" if d <= -30 else "In-line")
            return d, f"{tag} ({d:+.0f} bps)"
        d = round(((act - e) / abs(e)) * 100.0, 1)
        tag = "Beat" if d >= 2.0 else ("Miss" if d <= -2.0 else "In-line")
        return d, f"{tag} ({d:+.1f}%)"

    def amt(m: str, a: float, yv: float, qv: float, ek: Optional[str] = None, st: str = "normal") -> DeltaRow:
        ev = est.get(ek) if ek else None
        vv, vd = bm(a, ev, False)
        return DeltaRow(m, "₹ Cr", a, yv, qv, pct(a, yv), pct(a, qv), ev, vv, vd, st)

    def p_row(m: str, a: float, yv: float, qv: float, ek: Optional[str] = None, st: str = "sub") -> DeltaRow:
        ev = est.get(ek) if ek else None
        vv, vd = bm(a, ev, True)
        return DeltaRow(m, "%", a, yv, qv, bps(a, yv), bps(a, qv), ev, vv, vd, st)

    rows = [
        amt("Revenue from Ops", c.revenue, y.revenue, q.revenue, "revenue", "bold"),
        amt("Operating Expenses", c.expenses_ex_da_fin, y.expenses_ex_da_fin, q.expenses_ex_da_fin, None, "normal"),
        amt("EBITDA", c.ebitda, y.ebitda, q.ebitda, "ebitda", "highlight"),
        p_row("EBITDA Margin", c.ebitda_margin_pct, y.ebitda_margin_pct, q.ebitda_margin_pct, "ebitda_margin_pct", "sub"),
        amt("Other Income", c.other_income, y.other_income, q.other_income, None, "normal"),
        amt("Depreciation & Amort.", c.depreciation, y.depreciation, q.depreciation, None, "normal"),
        amt("Finance Costs", c.finance_cost, y.finance_cost, q.finance_cost, None, "normal"),
    ]
    if any(abs(x) > 0.001 for x in (c.share_of_associates_jv, y.share_of_associates_jv, q.share_of_associates_jv)):
        rows.append(amt("Share of Associates / JV", c.share_of_associates_jv, y.share_of_associates_jv, q.share_of_associates_jv, None, "normal"))
    rows += [
        amt("PBT (pre-exceptional)", c.pbt_before_exceptional, y.pbt_before_exceptional, q.pbt_before_exceptional, None, "bold"),
        amt("Exceptional Items (net)", c.signed_exceptional, y.signed_exceptional, q.signed_exceptional, None, "normal"),
        amt("Tax Expense", c.tax, y.tax, q.tax, None, "normal"),
        p_row("Effective Tax Rate", c.effective_tax_rate_pct, y.effective_tax_rate_pct, q.effective_tax_rate_pct, None, "sub"),
    ]
    if any(abs(x) > 0.001 for x in (c.regulatory_deferral, y.regulatory_deferral, q.regulatory_deferral)):
        rows.append(amt("Reg. Deferral Bal.", c.regulatory_deferral, y.regulatory_deferral, q.regulatory_deferral, None, "normal"))
    if any(abs(x) > 0.001 for x in (c.nci, y.nci, q.nci)):
        rows.append(amt("Non-Controlling Int.", c.nci, y.nci, q.nci, None, "normal"))
    rows += [
        amt("PAT (Reported)", c.pat, y.pat, q.pat, "pat", "highlight"),
        p_row("PAT Margin", c.pat_margin_pct, y.pat_margin_pct, q.pat_margin_pct, None, "sub"),
    ]
    mat_threshold = max(5.0, 0.01 * abs(c.pbt_before_exceptional))
    if abs(c.signed_exceptional) >= mat_threshold:
        rows.append(amt("Adj. PAT (ex-exc. proxy)", c.adj_pat_proxy, y.adj_pat_proxy, q.adj_pat_proxy, "pat", "bold"))
    return rows


def compute_bfsi_deltas(filing: BFSIExtractedFiling, estimates: Optional[Dict[str, Optional[float]]] = None) -> List[DeltaRow]:
    c, q, y = filing.current, filing.prev_quarter, filing.prev_year
    est = estimates or {}

    def pct(n: float, o: float) -> float:
        return round(((n - o) / abs(o)) * 100.0, 1) if o else 0.0

    def bps(n: float, o: float) -> float:
        return round((n - o) * 100.0, 0)

    def amt(m: str, a: float, yv: float, qv: float, ek: Optional[str] = None, st: str = "normal") -> DeltaRow:
        ev = est.get(ek) if ek else None
        vd = ""
        vv = None
        if ev:
            vv = round(((a - ev) / abs(ev)) * 100.0, 1)
            tag = "Beat" if vv >= 2.0 else ("Miss" if vv <= -2.0 else "In-line")
            vd = f"{tag} ({vv:+.1f}%)"
        return DeltaRow(m, "₹ Cr", a, yv, qv, pct(a, yv), pct(a, qv), ev, vv, vd, st)

    def p_row(m: str, a: float, yv: float, qv: float, st: str = "sub") -> DeltaRow:
        return DeltaRow(m, "%", a, yv, qv, bps(a, yv), bps(a, qv), None, None, "", st)

    rows = [
        amt("Interest Earned", c.interest_income, y.interest_income, q.interest_income, None, "normal"),
        amt("Interest Expended", c.interest_expended, y.interest_expended, q.interest_expended, None, "normal"),
        amt("Net Interest Income (NII)", c.nii, y.nii, q.nii, "revenue", "highlight"),
        amt("Other Income", c.other_income, y.other_income, q.other_income, None, "normal"),
        amt("Operating Expenses", c.operating_expenses, y.operating_expenses, q.operating_expenses, None, "normal"),
        p_row("Cost-to-Income Ratio", c.cost_to_income_pct, y.cost_to_income_pct, q.cost_to_income_pct, "sub"),
        amt("PPOP", c.ppop, y.ppop, q.ppop, "ebitda", "bold"),
        amt("Provisions & Conting.", c.provisions, y.provisions, q.provisions, None, "normal"),
    ]
    if any(abs(x) > 0.001 for x in (c.share_of_associates_jv, y.share_of_associates_jv, q.share_of_associates_jv)):
        rows.append(amt("Share of Associates / JV", c.share_of_associates_jv, y.share_of_associates_jv, q.share_of_associates_jv, None, "normal"))
    if any(abs(x) > 0.001 for x in (c.exceptional_items, y.exceptional_items, q.exceptional_items)):
        rows.append(amt("Exceptional Items (net)", c.exceptional_items, y.exceptional_items, q.exceptional_items, None, "normal"))
    rows += [
        amt("PBT", c.pbt, y.pbt, q.pbt, None, "bold"),
        amt("Tax Expense", c.tax, y.tax, q.tax, None, "normal"),
        p_row("Effective Tax Rate", c.effective_tax_rate_pct, y.effective_tax_rate_pct, q.effective_tax_rate_pct, "sub"),
        amt("PAT (Reported)", c.pat, y.pat, q.pat, "pat", "highlight"),
    ]
    if c.gnpa_pct > 0 or y.gnpa_pct > 0:
        rows.append(p_row("GNPA Ratio", c.gnpa_pct, y.gnpa_pct, q.gnpa_pct, "bold"))
    if c.nnpa_pct > 0 or y.nnpa_pct > 0:
        rows.append(p_row("NNPA Ratio", c.nnpa_pct, y.nnpa_pct, q.nnpa_pct, "sub"))
    return rows


# ---------------------------------------------------------------------------
# Stage 4: Constrained Single-Pass LLM Synthesis
# ---------------------------------------------------------------------------

SYNTHESIS_PROMPT = """You are a senior institutional sell-side equity research analyst writing a 2:35 PM "First Cut" flash.
Using ONLY the verified numbers table and footnote text below, write 3 to 5 crisp, factual bullet points explaining:
1. Headline Beat/Miss vs estimate and key YoY/QoQ shifts.
2. Main operational/margin (or NII/asset quality for BFSI) drivers explicitly stated in the footnotes.
3. Any material one-offs, exceptional charges/gains (note exact direction!), tax anomalies, or restated figures.
4. Any forward-looking update (guidance, capex, order book, dividend) explicitly mentioned.

Strict rules:
- NEVER recalculate numbers or invent figures not in the input.
- Cite footnote numbers (e.g., 'Note 4') whenever referencing a note.
- No hype words, no filler, institutional desk tone.
- Return a JSON object: {"bullets": ["...", "..."]}.
"""


def synthesize_commentary(
    deltas: List[DeltaRow],
    footnotes_text: str,
    flags: List[str],
    demo_mode: bool = False,
    model: str = DEFAULT_MODEL,
) -> List[str]:
    if demo_mode or not os.getenv("GEMINI_API_KEY"):
        return [
            "Revenue beat desk estimate (+4.3%) on strong volume growth (+14.2% YoY, +4.0% QoQ); EBITDA beat by +6.6% with margins expanding +120 bps YoY to 17.5%.",
            "Margin expansion was supported by softer raw material input costs and better operating leverage from higher plant utilization (Note 3).",
            "Headline PAT includes a ₹18.0 Cr one-time exceptional gain from sale of surplus land (Note 4); Adj. PAT removes this gain to ₹97.0 Cr (in line with estimate).",
            "Effective tax rate stood at 20.0% (down ~500 bps YoY) due to a deferred tax adjustment noted in the limited review filing (Note 5).",
        ]

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    payload = {"verified_numbers": [asdict(r) for r in deltas], "automated_flags": flags, "footnotes_text": footnotes_text}
    response = call_with_retry(
        lambda: client.models.generate_content(
            model=model,
            contents=[SYNTHESIS_PROMPT, json.dumps(payload, indent=2)],
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
        ),
        max_attempts=3,
        base_delay=2.5,
    )
    return json.loads(response.text).get("bullets", [])


# ---------------------------------------------------------------------------
# Stage 5: Institutional HTML Flash Note & Slack Card Builders
# ---------------------------------------------------------------------------

def _delta_badge(val: float, is_bps: bool) -> str:
    if val == 0:
        return "<span style='color:#64748b'>—</span>"
    color = "#047857" if val > 0 else "#b91c1c"
    bg = "#ecfdf5" if val > 0 else "#fef2f2"
    txt = f"{val:+.0f} bps" if is_bps else f"{val:+.1f}%"
    return f"<span style='color:{color};background:{bg};padding:2px 6px;border-radius:4px;font-weight:600;font-size:11.5px;white-space:nowrap'>{txt}</span>"


def _verdict_chip(verdict: str) -> str:
    if not verdict:
        return "<span style='color:#94a3b8'>—</span>"
    if verdict.startswith("Beat"):
        color, bg = "#065f46", "#d1fae5"
    elif verdict.startswith("Miss"):
        color, bg = "#991b1b", "#fee2e2"
    else:
        color, bg = "#334155", "#e2e8f0"
    return f"<span style='color:{color};background:{bg};padding:2px 7px;border-radius:999px;font-weight:600;font-size:11px;white-space:nowrap'>{html.escape(verdict)}</span>"


def _derive_period_labels(quarter_label: str) -> Tuple[str, str, str]:
    """Derives (actual_q, yoy_q, qoq_q) from e.g. 'Q2 FY26' -> ('Q2 FY26', 'Q2 FY25', 'Q1 FY26')."""
    m = re.search(r"Q([1-4])\s*FY\s*(\d{2,4})", str(quarter_label or ""), re.IGNORECASE)
    if not m:
        return (str(quarter_label or "").strip(), "", "")
    q_num = int(m.group(1))
    fy_num = int(m.group(2))
    actual_lbl = f"Q{q_num} FY{fy_num:02d}"
    yoy_lbl = f"Q{q_num} FY{fy_num - 1:02d}"
    qoq_q, qoq_fy = (4, fy_num - 1) if q_num == 1 else (q_num - 1, fy_num)
    qoq_lbl = f"Q{qoq_q} FY{qoq_fy:02d}"
    return (actual_lbl, yoy_lbl, qoq_lbl)


def build_email_html(flash: FlashOutput, client_mode: bool = False) -> str:
    badge_map = {
        "GREEN": ("✓ MATH VERIFIED", "#065f46", "#d1fae5"),
        "YELLOW": ("⚠ CHECK FOOTNOTE", "#92400e", "#fef3c7"),
        "RED": ("! HOLD — CHECK PDF", "#991b1b", "#fee2e2"),
    }
    if client_mode:
        b_txt, b_fg, b_bg = ("FIRST CUT · SOURCE VERIFIED", "#0f766e", "#ccfbf1")
    else:
        b_txt, b_fg, b_bg = badge_map.get(flash.confidence_badge, ("UNKNOWN", "#334155", "#e2e8f0"))

    kpi_names = (
        ["Net Interest Income (NII)", "PPOP", "PAT (Reported)", "GNPA Ratio"]
        if flash.sector_type == "BFSI"
        else ["Revenue from Ops", "EBITDA", "EBITDA Margin", "PAT (Reported)"]
    )
    row_lookup = {r.metric: r for r in flash.deltas}
    kpi_cards = []
    for k in kpi_names:
        r = row_lookup.get(k)
        if not r:
            continue
        is_bps = r.unit == "%"
        label_short = k.replace(" from Ops", "").replace(" (Reported)", "").replace("Net Interest Income (NII)", "NII")
        val_fmt = f"{r.actual:.2f}%" if is_bps else f"₹{r.actual:,.1f} Cr"
        kpi_cards.append(
            "<td style='width:25%;padding:0 5px'>"
            "<div style='background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:10px 12px'>"
            f"<div style='font-size:10px;text-transform:uppercase;letter-spacing:0.6px;color:#64748b;font-weight:700'>{html.escape(label_short)}</div>"
            f"<div style='font-size:16px;font-weight:700;color:#0f172a;margin:4px 0 6px'>{val_fmt}</div>"
            f"<div>{_delta_badge(r.yoy_delta, is_bps)} <span style='font-size:10px;color:#64748b'>YoY</span></div>"
            "</div></td>"
        )

    table_rows = []
    for idx, r in enumerate(flash.deltas):
        is_bps = r.unit == "%"
        if r.row_style == "highlight":
            tr_bg, fw, pad, border = "#eef2ff", "700", "8px 10px", "border-top:1px solid #c7d2fe;border-bottom:1px solid #c7d2fe;"
        elif r.row_style == "bold":
            tr_bg, fw, pad, border = "#ffffff", "700", "7px 10px", "border-bottom:1px solid #e2e8f0;"
        elif r.row_style == "sub":
            tr_bg, fw, pad, border = "#f8fafc", "500", "6px 10px 6px 20px", "border-bottom:1px solid #e2e8f0;"
        else:
            tr_bg = "#ffffff" if idx % 2 == 0 else "#fcfcfd"
            fw, pad, border = "400", "6px 10px", "border-bottom:1px solid #f1f5f9;"

        val_s = f"{r.actual:.2f}%" if is_bps else f"{r.actual:,.2f}"
        yoy_s = f"{r.yoy_prev:.2f}%" if is_bps else f"{r.yoy_prev:,.2f}"
        qoq_s = f"{r.qoq_prev:.2f}%" if is_bps else f"{r.qoq_prev:,.2f}"
        yoy_chg_txt = f"{r.yoy_delta:+.0f} bps" if is_bps else f"{r.yoy_delta:+.1f}%"
        qoq_chg_txt = f"{r.qoq_delta:+.0f} bps" if is_bps else f"{r.qoq_delta:+.1f}%"
        y_col = "#047857" if r.yoy_delta > 0 else ("#b91c1c" if r.yoy_delta < 0 else "#64748b")
        q_col = "#047857" if r.qoq_delta > 0 else ("#b91c1c" if r.qoq_delta < 0 else "#64748b")

        table_rows.append(
            f"<tr style='background:{tr_bg};font-size:{'12px' if r.row_style == 'sub' else '12.5px'}'>"
            f"<td style='padding:{pad};{border}font-weight:{fw};color:{'#475569' if r.row_style == 'sub' else '#0f172a'}'>{html.escape(r.metric)}</td>"
            f"<td style='padding:6px 10px;{border}text-align:right;font-weight:{fw};color:#0f172a'>{val_s}</td>"
            f"<td style='padding:6px 10px;{border}text-align:right;color:#64748b'>{yoy_s}</td>"
            f"<td style='padding:6px 10px;{border}text-align:right;font-weight:600;color:{y_col};white-space:nowrap'>{yoy_chg_txt}</td>"
            f"<td style='padding:6px 10px;{border}text-align:right;color:#64748b'>{qoq_s}</td>"
            f"<td style='padding:6px 10px;{border}text-align:right;font-weight:600;color:{q_col};white-space:nowrap'>{qoq_chg_txt}</td>"
            f"<td style='padding:6px 10px;{border}text-align:right'>{_verdict_chip(r.verdict)}</td>"
            "</tr>"
        )

    flags_html = ""
    if flash.flags:
        items = "".join(f"<li style='margin-bottom:4px'>{html.escape(f)}</li>" for f in flash.flags)
        if client_mode:
            flags_html = (
                "<div style='background:#f8fafc;border:1px solid #cbd5e1;border-left:4px solid #475569;"
                "border-radius:6px;padding:10px 14px;margin:14px 0;font-size:12.5px;color:#334155'>"
                "<div style='font-weight:700;margin-bottom:4px'>Key Note / Footnote Highlight</div>"
                f"<ul style='margin:0;padding-left:18px'>{items}</ul></div>"
            )
        else:
            flags_html = (
                "<div style='background:#fffbeb;border:1px solid #fde68a;border-left:4px solid #f59e0b;"
                "border-radius:6px;padding:10px 14px;margin:14px 0;font-size:12.5px;color:#78350f'>"
                "<div style='font-weight:700;margin-bottom:4px'>Analyst Check Flags</div>"
                f"<ul style='margin:0;padding-left:18px'>{items}</ul></div>"
            )

    bullets_html = "".join(f"<li style='margin-bottom:7px'>{html.escape(b)}</li>" for b in flash.commentary_bullets)
    passed = sum(1 for c in flash.checks if c.severity == "PASS")
    warns = sum(1 for c in flash.checks if c.severity == "WARN")
    fails = sum(1 for c in flash.checks if c.severity == "FAIL")
    src_link = html.escape(flash.source_url or "https://www.nseindia.com")
    table_title = "Detailed BFSI P&amp;L Snapshot (₹ Cr)" if flash.sector_type == "BFSI" else "Detailed P&amp;L Snapshot (₹ Cr)"
    act_q, yoy_q, qoq_q = _derive_period_labels(flash.quarter_label)
    sub_s = lambda lbl: f"<br><span style='font-size:9.5px;font-weight:600;color:#64748b'>{html.escape(lbl)}</span>" if lbl else ""
    notes_list = []
    if flash.entity_type == "Consolidated":
        notes_list.append("Consolidated PAT prioritizes profit attributable to owners of the parent where reported.")
    if any("Adj. PAT" in r.metric for r in flash.deltas):
        notes_list.append("Adj. PAT (ex-exc. proxy) removes the pre-tax exceptional item without tax-shield adjustment.")
    method_notes_html = (
        f"<div style='font-size:10.5px;color:#64748b;margin-top:6px;line-height:1.4'><strong>Notes:</strong> {' &bull; '.join(notes_list)}</div>"
        if notes_list else ""
    )

    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{html.escape(flash.company_name)} ({html.escape(flash.ticker)}) — {html.escape(flash.quarter_label)} First Cut</title></head>"
        "<body style='margin:0;padding:20px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Arial,sans-serif'>"
        "<div style='max-width:760px;margin:0 auto;background:#ffffff;border-radius:10px;overflow:hidden;border:1px solid #e2e8f0'>"
        "<div style='background:#0f172a;color:#ffffff;padding:18px 24px'><table style='width:100%;border-collapse:collapse'><tr>"
        "<td><div style='font-size:10px;letter-spacing:1.4px;text-transform:uppercase;color:#94a3b8;font-weight:700'>Institutional Equity Research &bull; First Cut Flash</div>"
        f"<div style='font-size:21px;font-weight:700;margin-top:4px'>{html.escape(flash.company_name)} <span style='color:#93c5fd;font-size:16px;font-weight:500'>({html.escape(flash.ticker)})</span></div>"
        f"<div style='font-size:12.5px;color:#cbd5e1;margin-top:3px'>{html.escape(flash.quarter_label)} Results &bull; {html.escape(flash.entity_type)} &bull; {html.escape(flash.sector_type)} &bull; All figures in ₹ Cr (except %)</div></td>"
        f"<td style='text-align:right;vertical-align:top'><span style='display:inline-block;background:{b_bg};color:{b_fg};padding:5px 10px;border-radius:999px;font-size:10.5px;font-weight:700'>{b_txt}</span>"
        f"<div style='font-size:11px;color:#94a3b8;margin-top:6px'>{html.escape(flash.generated_at)}</div></td>"
        "</tr></table></div>"
        f"<div style='padding:20px 24px'><table style='width:100%;border-collapse:separate;margin:0 -5px 16px'><tr>{''.join(kpi_cards)}</tr></table>"
        f"{flags_html}"
        f"<div style='font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.6px;color:#334155;margin:14px 0 6px'>{table_title}</div>"
        "<table style='width:100%;border-collapse:collapse;border:1px solid #e2e8f0'>"
        "<thead><tr style='background:#f1f5f9;font-size:11px;text-transform:uppercase;color:#475569'>"
        "<th style='padding:8px 10px;text-align:left;border-bottom:1px solid #cbd5e1'>Line Item</th>"
        f"<th style='padding:8px 10px;text-align:right;border-bottom:1px solid #cbd5e1'>Actual{sub_s(act_q)}</th>"
        f"<th style='padding:8px 10px;text-align:right;border-bottom:1px solid #cbd5e1'>YoY Base{sub_s(yoy_q)}</th>"
        "<th style='padding:8px 10px;text-align:right;border-bottom:1px solid #cbd5e1'>YoY Δ</th>"
        f"<th style='padding:8px 10px;text-align:right;border-bottom:1px solid #cbd5e1'>QoQ Base{sub_s(qoq_q)}</th>"
        "<th style='padding:8px 10px;text-align:right;border-bottom:1px solid #cbd5e1'>QoQ Δ</th>"
        "<th style='padding:8px 10px;text-align:right;border-bottom:1px solid #cbd5e1'>vs. Est</th>"
        f"</tr></thead><tbody>{''.join(table_rows)}</tbody></table>{method_notes_html}"
        "<div style='background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:14px 18px;margin-top:18px'>"
        "<div style='font-size:12px;font-weight:700;text-transform:uppercase;color:#0f172a;margin-bottom:8px'>Key Takeaways — First Cut</div>"
        f"<ul style='margin:0;padding-left:18px;font-size:13px;line-height:1.5;color:#1e293b'>{bullets_html}</ul></div>"
        f"<div style='border-top:1px solid #e2e8f0;margin-top:18px;padding-top:12px;font-size:11px;color:#64748b;line-height:1.45'>"
        + (
            f"<strong>Source:</strong> <a href='{src_link}' style='color:#2563eb;text-decoration:none'>Exchange Reg 33 Filing (Page {flash.source_page})</a> &bull; "
            "<strong>Status:</strong> XBRL Reconciliation Pending"
            "<br><span style='font-size:10px;color:#94a3b8'>For informational purposes only; figures extracted from official exchange filings and subject to final XBRL verification.</span>"
            if client_mode else
            f"<strong>Source:</strong> <a href='{src_link}' style='color:#2563eb;text-decoration:none'>Reg 33 PDF (Page {flash.source_page})</a> &bull; "
            f"<strong>Firewall:</strong> {passed} PASS / {warns} WARN / {fails} FAIL &bull; <strong>Runtime:</strong> {flash.elapsed_ms} ms"
        )
        + "</div></div></div></body></html>"
    )


def build_slack_approval_payload(flash: FlashOutput) -> Dict[str, Any]:
    badge_emoji = {"GREEN": "🟢", "YELLOW": "🟡", "RED": "🔴"}.get(flash.confidence_badge, "⚪")
    table_lines = ["Line Item                 | Actual   | YoY      | QoQ      | vs Est"]
    for r in flash.deltas:
        yoy_s = f"{r.yoy_delta:+.0f} bps" if r.unit == "%" else f"{r.yoy_delta:+.1f}%"
        qoq_s = f"{r.qoq_delta:+.0f} bps" if r.unit == "%" else f"{r.qoq_delta:+.1f}%"
        table_lines.append(f"{r.metric:<25} | {r.actual:>8.2f} | {yoy_s:>8} | {qoq_s:>8} | {r.verdict or '—'}")
    return {"blocks": [
        {"type": "header", "text": {"type": "plain_text", "text": f"{badge_emoji} FIRST CUT: {flash.company_name} ({flash.ticker}) — {flash.quarter_label}"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "```" + "\n".join(table_lines) + "```"}},
    ]}


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def run_pipeline(
    raw_filing: Any,
    historical_db: Optional[Dict[str, Optional[float]]] = None,
    estimates: Optional[Dict[str, Optional[float]]] = None,
    demo_mode: bool = False,
    model: str = DEFAULT_MODEL,
) -> FlashOutput:
    t0 = time.perf_counter()
    _, factor = detect_unit_multiplier(raw_filing.raw_unit)

    if getattr(raw_filing, "sector_type", "NORMAL") == "BFSI":
        bf = BFSIExtractedFiling(
            ticker=raw_filing.ticker, company_name=raw_filing.company_name,
            quarter_label=raw_filing.quarter_label, entity_type=raw_filing.entity_type,
            raw_unit="Crores", source_page=raw_filing.source_page,
            current=scale_bfsi_period(raw_filing.current, factor),
            prev_quarter=scale_bfsi_period(raw_filing.prev_quarter, factor),
            prev_year=scale_bfsi_period(raw_filing.prev_year, factor),
            footnotes_text=raw_filing.footnotes_text, source_url=raw_filing.source_url,
        )
        checks, flags = run_bfsi_firewall(bf, historical_db=historical_db)
        deltas = compute_bfsi_deltas(bf, estimates=estimates)
        filing_out: Any = bf
    else:
        nf = ExtractedFiling(
            ticker=raw_filing.ticker, company_name=raw_filing.company_name,
            quarter_label=raw_filing.quarter_label, entity_type=raw_filing.entity_type,
            raw_unit="Crores", source_page=raw_filing.source_page,
            current=scale_period(raw_filing.current, factor),
            prev_quarter=scale_period(raw_filing.prev_quarter, factor),
            prev_year=scale_period(raw_filing.prev_year, factor),
            footnotes_text=raw_filing.footnotes_text, source_url=raw_filing.source_url,
        )
        checks, flags = run_accounting_firewall(nf, historical_db=historical_db)
        deltas = compute_deltas(nf, estimates=estimates)
        filing_out = nf

    badge = "RED" if any(c.severity == "FAIL" for c in checks) else ("YELLOW" if any(c.severity == "WARN" for c in checks) else "GREEN")
    bullets = synthesize_commentary(deltas, filing_out.footnotes_text, flags, demo_mode=demo_mode, model=model)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    return FlashOutput(
        ticker=filing_out.ticker, company_name=filing_out.company_name,
        quarter_label=filing_out.quarter_label, entity_type=filing_out.entity_type,
        generated_at=datetime.now().strftime("%d %b %Y, %H:%M IST"),
        elapsed_ms=elapsed_ms, confidence_badge=badge,
        sector_type=getattr(filing_out, "sector_type", "NORMAL"),
        checks=checks, deltas=deltas, commentary_bullets=bullets, flags=flags,
        source_url=filing_out.source_url, source_page=filing_out.source_page,
    )


def build_demo_filing(inject_unit_error: bool = False) -> Tuple[ExtractedFiling, Dict[str, Optional[float]], Dict[str, Optional[float]]]:
    raw_unit_label = "Crores" if inject_unit_error else "Lakhs"
    filing = ExtractedFiling(
        ticker="XYZIND", company_name="XYZ Industrials Ltd", quarter_label="Q3 FY27",
        entity_type="Consolidated", raw_unit=raw_unit_label, source_page=6,
        current=PeriodMetrics(
            "3M ended Dec 31, 2026", 120000.0, 1500.0, 121500.0, 99000.0, 6500.0, 3425.0,
            108925.0, 12575.0, 1800.0, 14375.0, 2875.0, 11500.0,
        ),
        prev_quarter=PeriodMetrics(
            "3M ended Sep 30, 2026", 115385.0, 1400.0, 116785.0, 95770.0, 6200.0, 3300.0,
            105270.0, 11515.0, 0.0, 11515.0, 2900.0, 8615.0,
        ),
        prev_year=PeriodMetrics(
            "3M ended Dec 31, 2025", 105079.0, 1200.0, 106279.0, 87951.0, 5800.0, 3100.0,
            96851.0, 9428.0, 0.0, 9428.0, 2360.0, 7068.0,
        ),
        footnotes_text="Note 3: Operating margins improved 120 bps YoY. Note 4: Exceptional gain of Rs. 1,800 Lakhs on land sale. Note 5: Deferred tax adjustment lowered effective tax rate.",
        source_url="https://www.nseindia.com/companies-listing/corporate-filings-announcements",
    )
    historical_db: Dict[str, Optional[float]] = {"prev_year_revenue_cr": 1050.79, "prev_quarter_revenue_cr": 1153.85}
    estimates: Dict[str, Optional[float]] = {"revenue": 1150.0, "ebitda": 197.0, "pat": 97.0, "ebitda_margin_pct": 17.1}
    return filing, historical_db, estimates


def print_console_report(title: str, flash: FlashOutput) -> None:
    print("\n" + "=" * 84)
    print(title)
    print("=" * 84)
    print(f"{flash.company_name} ({flash.ticker}) | {flash.quarter_label} | {flash.sector_type} | Badge: {flash.confidence_badge}")
    print("-" * 84)
    print(f"{'Line Item':<26} {'Actual':>10} {'YoY Δ':>10} {'QoQ Δ':>10} {'vs. Est':>20}")
    for r in flash.deltas:
        yoy_s = f"{r.yoy_delta:+.0f} bps" if r.unit == "%" else f"{r.yoy_delta:+.1f}%"
        qoq_s = f"{r.qoq_delta:+.0f} bps" if r.unit == "%" else f"{r.qoq_delta:+.1f}%"
        print(f"{r.metric:<26} {r.actual:>10.2f} {yoy_s:>10} {qoq_s:>10} {(r.verdict or '—'):>20}")
    print("-" * 84)
    fails = [c for c in flash.checks if c.severity == "FAIL"]
    warns = [c for c in flash.checks if c.severity == "WARN"]
    print(f"Firewall: {len(flash.checks) - len(fails) - len(warns)} PASS | {len(warns)} WARN | {len(fails)} FAIL")
    for c in fails + warns:
        print(f"  [{c.severity}] {c.name}: {c.detail}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Sell-Side Real-Time Earnings Flash Pipeline (v4)")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--pdf", type=str)
    parser.add_argument("--ticker", type=str, default="", help="Optional override (auto-detected from PDF if blank).")
    parser.add_argument("--company", type=str, default="", help="Optional override (auto-detected from PDF if blank).")
    parser.add_argument("--sector", type=str, default="", choices=["", "NORMAL", "BFSI"])
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL)
    parser.add_argument("--export-html", type=str, default="flash_preview.html")
    parser.add_argument("--export-slack", type=str, default="slack_card.json")
    args = parser.parse_args()

    if args.demo or not args.pdf:
        f_ok, db, est = build_demo_filing(False)
        out_ok = run_pipeline(f_ok, historical_db=db, estimates=est, demo_mode=True, model=args.model)
        print_console_report("DEMO: NORMAL Corporate Filing (with ₹18 Cr gain removed in Adj. PAT)", out_ok)
        with open(args.export_html, "w", encoding="utf-8") as fh:
            fh.write(build_email_html(out_ok))
        with open(args.export_slack, "w", encoding="utf-8") as fh:
            json.dump(build_slack_approval_payload(out_ok), fh, indent=2)
        return

    cov = load_coverage_csv()
    hist = load_history_csv()
    t_key = args.ticker.strip().upper()
    meta = cov.get(t_key, {})
    sector = args.sector or meta.get("sector_type", "NORMAL")
    prefer_cons = meta.get("prefer_consolidated", sector != "BFSI")
    pages = locate_pl_pages(args.pdf, prefer_consolidated=prefer_cons, sector_type=sector)

    filing = extract_with_gemini_vision(
        args.pdf, ticker=t_key, company_name=args.company, page_numbers=pages, model=args.model, sector_type=sector
    )
    h_row = hist.get(filing.ticker, {})
    out = run_pipeline(filing, historical_db=h_row or None, estimates=h_row or None, demo_mode=False, model=args.model)

    fails = [c for c in out.checks if c.severity == "FAIL"]
    if fails and os.getenv("GEMINI_API_KEY"):
        note = "CAREFULLY RE-CHECK THESE FAILED MATH LINES (watch 6 vs 3, 8 vs 3, 5 vs 6):\n" + "\n".join(f"- {c.name}: {c.detail}" for c in fails)
        f2 = extract_with_gemini_vision(args.pdf, filing.ticker, filing.company_name, pages, args.model, sector, scale=3.5, verify_note=note)
        o2 = run_pipeline(f2, historical_db=h_row or None, estimates=h_row or None, demo_mode=False, model=args.model)
        if sum(1 for c in o2.checks if c.severity == "FAIL") < len(fails):
            out = o2

    print_console_report(f"LIVE RUN: {out.company_name} ({out.ticker})", out)
    with open(args.export_html, "w", encoding="utf-8") as fh:
        fh.write(build_email_html(out))
    with open(args.export_slack, "w", encoding="utf-8") as fh:
        json.dump(build_slack_approval_payload(out), fh, indent=2)


if __name__ == "__main__":
    main()