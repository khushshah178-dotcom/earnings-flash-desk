#!/usr/bin/env python3
"""
watcher.py — Step 3: Real-Time NSE / BSE Corporate Announcements Watcher
------------------------------------------------------------------------
Polls NSE (primary) and BSE (secondary) corporate announcement feeds every
15 seconds, detects Regulation 33 Financial Results PDFs for tickers listed
in coverage.csv, downloads them, runs earnings_flash_pipeline.py, and saves
ready-to-send HTML flashes + JSON audit records (with optional Slack alert).

Usage (Windows PowerShell):
    python watcher.py --demo-test          # Instant offline test (no internet/key)
    python watcher.py --dry-run --once     # Check live feed once, don't run Gemini
    python watcher.py --interval 15        # Live 15-second watcher loop

Optional environment variables:
    GEMINI_API_KEY       Required for live PDF extraction (not needed for --demo-test)
    SLACK_WEBHOOK_URL    Optional Slack incoming webhook URL for instant desk alerts
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import requests
except ImportError:
    requests = None  # Handled gracefully for --demo-test

import earnings_flash_pipeline as pipeline

IST = timezone(timedelta(hours=5, minutes=30))

NSE_HOME = "https://www.nseindia.com"
NSE_ANN_API = "https://www.nseindia.com/api/corporate-announcements?index=equities"
BSE_ANN_API = (
    "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w"
    "?pageno=1&strCat=Result&strPrevDate={from_dt}&strScrip=&strSearch=P&strToDate={to_dt}&strType=C"
)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
    "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-announcements",
}

RESULTS_KEYWORDS = re.compile(
    r"(financial\s+result|unaudited\s+(standalone|consolidated|financial)|"
    r"audited\s+(standalone|consolidated|financial)|"
    r"regulation\s+33|reg\.?\s*33|quarterly\s+result|half\s*yearly\s+result|"
    r"integrated\s+filing\s*[-–]?\s*financial)",
    re.IGNORECASE,
)

EXCLUDE_KEYWORDS = re.compile(
    r"(transcript|conference\s+call|earnings\s+call|audio\s+recording|"
    r"press\s+release|media\s+release|investor\s+presentation|"
    r"reclassification|scheme\s+of\s+amalgamation|amalgamation|demerger|"
    r"monitoring\s+agency|newspaper|publication|advertisement|"
    r"postal\s+ballot|allotment\s+of|esop|trading\s+window|record\s+date|"
    r"analyst\s+meet|investor\s+meet|intimation\s+of\s+board\s+meeting|"
    r"notice\s+of\s+board\s+meeting|change\s+in\s+director|resignation)",
    re.IGNORECASE,
)


def now_ist_str() -> str:
    return datetime.now(IST).strftime("%d %b %Y, %H:%M:%S IST")


def safe_filename(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_")


def make_filing_id(source: str, ticker: str, pdf_url: str, announced_at: str) -> str:
    raw = f"{source}|{ticker}|{pdf_url}|{announced_at}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def is_results_filing(subject: str, desc: str, pdf_url: str = "") -> bool:
    combined = f"{subject} {desc} {pdf_url}".strip()
    if not combined:
        return False
    if EXCLUDE_KEYWORDS.search(combined):
        return False
    return bool(RESULTS_KEYWORDS.search(combined))


def load_seen_filings(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_seen_filings(path: Path, seen: Dict[str, Any]) -> None:
    path.write_text(json.dumps(seen, indent=2, ensure_ascii=False), encoding="utf-8")


def send_slack_alert(webhook_url: str, flash: pipeline.FlashOutput, html_path: Path) -> bool:
    if not webhook_url or requests is None:
        return False
    badge_emoji = {"GREEN": "✅", "YELLOW": "⚠️", "RED": "🛑"}.get(flash.confidence_badge, "ℹ️")
    lines = [
        f"{badge_emoji} *{flash.company_name} ({flash.ticker}) — {flash.quarter_label}*",
        f"Badge: `{flash.confidence_badge}` | Basis: {flash.entity_type} | Template: {flash.sector_type}",
        f"Saved HTML: `{html_path.name}` | {flash.generated_at}",
    ]
    if flash.flags:
        lines.append("Flags: " + " ; ".join(flash.flags[:2]))
    payload = {"text": "\n".join(lines)}
    try:
        r = requests.post(webhook_url, json=payload, timeout=10)
        return r.status_code < 300
    except Exception as exc:
        print(f"  [Slack] Could not send webhook alert: {exc}")
        return False


def create_nse_session() -> Any:
    if requests is None:
        raise RuntimeError("Install 'requests' first: pip install requests")
    sess = requests.Session()
    sess.headers.update(BROWSER_HEADERS)
    # Warm up cookies on NSE homepage (NSE blocks direct API hits without cookies)
    try:
        sess.get(NSE_HOME, timeout=12)
    except Exception:
        pass
    return sess


def fetch_nse_announcements(sess: Any) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    r = sess.get(NSE_ANN_API, timeout=15)
    if r.status_code in (401, 403):
        # Refresh cookies once and retry
        sess.get(NSE_HOME, timeout=12)
        r = sess.get(NSE_ANN_API, timeout=15)
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        return items
    for row in data:
        pdf_url = str(row.get("attchmntFile") or "").strip()
        if not pdf_url.lower().endswith(".pdf"):
            continue
        items.append(
            {
                "source": "NSE",
                "ticker": str(row.get("symbol") or "").strip().upper(),
                "company_name": str(row.get("sm_name") or "").strip(),
                "subject": str(row.get("desc") or "").strip(),
                "desc": str(row.get("attchmntText") or "").strip(),
                "pdf_url": pdf_url,
                "announced_at": str(row.get("an_dt") or "").strip(),
            }
        )
    return items


def fetch_nse_history(
    sess: Any,
    ticker: str,
    from_date: datetime,
    to_date: datetime,
) -> List[Dict[str, str]]:
    """Fetch past Financial Results PDFs for a specific NSE symbol & date range."""
    sym = ticker.strip().upper()
    f_str = from_date.strftime("%d-%m-%Y")
    t_str = to_date.strftime("%d-%m-%Y")
    url = (
        f"https://www.nseindia.com/api/corporate-announcements"
        f"?index=equities&symbol={sym}&from_date={f_str}&to_date={t_str}"
    )
    r = sess.get(url, timeout=20)
    if r.status_code in (401, 403):
        sess.get(NSE_HOME, timeout=12)
        r = sess.get(url, timeout=20)
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        return []
    out: List[Dict[str, str]] = []
    for row in data:
        pdf_url = str(row.get("attchmntFile") or "").strip()
        if not pdf_url.lower().endswith(".pdf"):
            continue
        subj = str(row.get("desc") or "").strip()
        desc = str(row.get("attchmntText") or "").strip()
        if not is_results_filing(subj, desc, pdf_url):
            continue
        out.append(
            {
                "source": "NSE",
                "ticker": sym,
                "company_name": str(row.get("sm_name") or "").strip(),
                "subject": subj,
                "desc": desc,
                "pdf_url": pdf_url,
                "announced_at": str(row.get("an_dt") or "").strip(),
            }
        )
    return out


def fetch_bse_announcements() -> List[Dict[str, str]]:
    if requests is None:
        return []
    today = datetime.now(IST)
    from_dt = (today - timedelta(days=1)).strftime("%Y%m%d")
    to_dt = today.strftime("%Y%m%d")
    url = BSE_ANN_API.format(from_dt=from_dt, to_dt=to_dt)
    headers = {
        "User-Agent": BROWSER_HEADERS["User-Agent"],
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.bseindia.com/",
    }
    r = requests.get(url, headers=headers, timeout=15)
    r.raise_for_status()
    payload = r.json()
    rows = payload.get("Table", []) if isinstance(payload, dict) else []
    items: List[Dict[str, str]] = []
    for row in rows:
        att = str(row.get("ATTACHMENTNAME") or "").strip()
        if not att.lower().endswith(".pdf"):
            continue
        pdf_url = f"https://www.bseindia.com/xml-data/corpfiling/AttachLive/{att}"
        ticker = str(row.get("SCRIP_CD") or "").strip().upper()
        items.append(
            {
                "source": "BSE",
                "ticker": ticker,
                "company_name": str(row.get("SLONGNAME") or "").strip(),
                "subject": str(row.get("CATEGORYNAME") or "").strip(),
                "desc": str(row.get("NEWSSUB") or "").strip(),
                "pdf_url": pdf_url,
                "announced_at": str(row.get("NEWS_DT") or "").strip(),
            }
        )
    return items


def download_pdf(pdf_url: str, dest_path: Path, sess: Optional[Any] = None) -> Path:
    client = sess or requests
    if client is None:
        raise RuntimeError("Install 'requests' first: pip install requests")
    headers = {"User-Agent": BROWSER_HEADERS["User-Agent"]}
    r = client.get(pdf_url, headers=headers, timeout=30)
    r.raise_for_status()
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_bytes(r.content)
    return dest_path


def save_flash_outputs(
    flash: pipeline.FlashOutput,
    out_dir: Path,
    pdf_url: str = "",
) -> Tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    base = safe_filename(f"{flash.ticker}_{flash.quarter_label}_{flash.entity_type}")
    html_path = out_dir / f"{base}.html"
    json_path = out_dir / f"{base}.json"

    html_path.write_text(pipeline.build_email_html(flash), encoding="utf-8")

    # Compact JSON record used by xbrl_reconcile.py for evening audit diff
    delta_map: Dict[str, float] = {}
    for d in flash.deltas:
        if "Cr" in str(d.unit):
            delta_map[d.metric] = d.actual

    record = {
        "ticker": flash.ticker,
        "company_name": flash.company_name,
        "quarter_label": flash.quarter_label,
        "entity_type": flash.entity_type,
        "sector_type": flash.sector_type,
        "confidence_badge": flash.confidence_badge,
        "generated_at": flash.generated_at,
        "source_url": pdf_url or flash.source_url,
        "source_page": flash.source_page,
        "flags": flash.flags,
        "amounts_inr_cr": delta_map,
    }
    json_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return html_path, json_path


def process_filing(
    item: Dict[str, str],
    coverage: Dict[str, Any],
    history: Dict[str, Any],
    downloads_dir: Path,
    flashes_dir: Path,
    api_key: str,
    model: str,
    dry_run: bool,
    sess: Optional[Any],
    slack_webhook: str,
) -> Tuple[bool, str]:
    ticker = item["ticker"]
    cov_entry = coverage.get(ticker)
    sector_type = cov_entry.sector_type if cov_entry else "NORMAL"
    prefer_basis = cov_entry.prefer_basis if cov_entry else "Consolidated"

    print(
        f"[{now_ist_str()}] NEW FILING: {item['source']} | {ticker} ({sector_type}) | {item['desc'][:80]}"
    )

    if dry_run:
        return True, "dry-run"

    if not api_key:
        print("  [SKIP] GEMINI_API_KEY not set. Set it first or run with --dry-run.")
        return False, "missing-api-key"

    fname = safe_filename(f"{item['source']}_{ticker}_{datetime.now(IST).strftime('%Y%m%d_%H%M%S')}.pdf")
    pdf_path = downloads_dir / fname
    download_pdf(item["pdf_url"], pdf_path, sess=sess)
    print(f"  Downloaded -> {pdf_path.name} ({pdf_path.stat().st_size / 1024:.0f} KB)")

    os.environ["GEMINI_API_KEY"] = api_key
    raw_filing = pipeline.extract_with_gemini_vision(
        pdf_path=str(pdf_path),
        ticker=ticker,
        company_name=company_name,
        model=model,
        sector_type=sector_type,
        scale=3.0,
    )
    raw_filing.source_url = item["pdf_url"]
    hist_entry = history.get(ticker, {}) if isinstance(history, dict) else {}
    flash = pipeline.run_pipeline(
        raw_filing,
        historical_db=hist_entry.get("historical") if isinstance(hist_entry, dict) else None,
        estimates=hist_entry.get("estimates") if isinstance(hist_entry, dict) else None,
        demo_mode=False,
        model=model,
    )
    html_path, json_path = save_flash_outputs(flash, flashes_dir, pdf_url=item["pdf_url"])
    print(
        f"  DONE -> Badge: {flash.confidence_badge} | HTML: {html_path.name} | JSON: {json_path.name}"
    )
    if slack_webhook:
        sent = send_slack_alert(slack_webhook, flash, html_path)
        print(f"  Slack alert: {'sent' if sent else 'failed'}")
    return True, f"processed:{flash.confidence_badge}"


def run_demo_test(coverage_path: Path, history_path: Path, flashes_dir: Path, seen_path: Path) -> None:
    """Offline end-to-end simulation of a live filing arriving (no internet or API key)."""
    print(f"[{now_ist_str()}] Running watcher.py --demo-test (offline simulation)...")
    coverage = pipeline.load_coverage_csv(str(coverage_path))
    history = pipeline.load_history_csv(str(history_path))
    print(f"  Loaded watchlist: {len(coverage)} tickers | history: {len(history)} tickers")

    mock_announcements = [
        {
            "source": "NSE",
            "ticker": "HINDUNILVR",
            "company_name": "Hindustan Unilever Limited",
            "subject": "Outcome of Board Meeting",
            "desc": "Unaudited Financial Results for the quarter ended September 30, 2026 under Regulation 33",
            "pdf_url": "https://example.invalid/hul_q2_fy27.pdf",
            "announced_at": "28-Oct-2026 09:46:34",
        },
        {
            "source": "NSE",
            "ticker": "HINDUNILVR",
            "company_name": "Hindustan Unilever Limited",
            "subject": "Trading Window",
            "desc": "Closure of trading window for insiders",
            "pdf_url": "https://example.invalid/hul_tw.pdf",
            "announced_at": "28-Oct-2026 09:00:00",
        },
        {
            "source": "NSE",
            "ticker": "UNWATCHEDCO",
            "company_name": "Unwatched Corp",
            "subject": "Financial Results",
            "desc": "Unaudited Financial Results for Q2 FY27",
            "pdf_url": "https://example.invalid/unwatched.pdf",
            "announced_at": "28-Oct-2026 09:50:00",
        },
    ]

    matched = [
        row
        for row in mock_announcements
        if row["ticker"] in coverage and is_results_filing(row["subject"], row["desc"], row["pdf_url"])
    ]
    assert len(matched) == 1 and matched[0]["ticker"] == "HINDUNILVR", f"Filter failed: {matched}"
    print(f"  Filter PASS: matched {len(matched)}/{len(mock_announcements)} announcements -> {matched[0]['ticker']}")

    # Dedupe test using temporary in-memory map + saving demo record to seen_path
    seen = load_seen_filings(seen_path)
    fid = make_filing_id(
        matched[0]["source"], matched[0]["ticker"], matched[0]["pdf_url"], matched[0]["announced_at"]
    )
    demo_filing, demo_hist, demo_est = pipeline.build_demo_filing()
    flash = pipeline.run_pipeline(demo_filing, demo_hist, demo_est, demo_mode=True)
    html_path, json_path = save_flash_outputs(flash, flashes_dir, pdf_url=matched[0]["pdf_url"])
    seen[fid] = {
        "ticker": flash.ticker,
        "status": "demo-verified",
        "seen_at": now_ist_str(),
        "html": html_path.name,
        "json": json_path.name,
    }
    save_seen_filings(seen_path, seen)

    assert html_path.exists() and json_path.exists()
    # Second pass must deduplicate
    assert fid in load_seen_filings(seen_path)
    print(f"  Dedupe PASS: filing ID {fid} recorded in {seen_path.name}")
    print(f"  Export PASS: {html_path.name} ({html_path.stat().st_size} bytes), {json_path.name}")
    print("WATCHER DEMO-TEST PASSED!")


def main() -> None:
    parser = argparse.ArgumentParser(description="Real-time NSE/BSE Earnings Flash Watcher")
    parser.add_argument("--coverage", default="coverage.csv", help="Path to coverage.csv watchlist")
    parser.add_argument("--history", default="history.csv", help="Path to history.csv estimates")
    parser.add_argument("--interval", type=int, default=15, help="Poll interval in seconds (default: 15)")
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    parser.add_argument("--dry-run", action="store_true", help="Detect filings without calling Gemini")
    parser.add_argument("--demo-test", action="store_true", help="Run offline end-to-end simulation")
    parser.add_argument("--model", default=pipeline.DEFAULT_MODEL, help="Gemini model name")
    parser.add_argument("--downloads-dir", default="downloads", help="Folder for downloaded PDFs")
    parser.add_argument("--flashes-dir", default="flashes", help="Folder for generated HTML/JSON flashes")
    parser.add_argument("--seen-file", default="seen_filings.json", help="Dedupe ledger file")
    parser.add_argument("--ticker", default="", help="Optional single ticker filter")
    args = parser.parse_args()

    coverage_path = Path(args.coverage)
    history_path = Path(args.history)
    downloads_dir = Path(args.downloads_dir)
    flashes_dir = Path(args.flashes_dir)
    seen_path = Path(args.seen_file)

    if args.demo_test:
        run_demo_test(coverage_path, history_path, flashes_dir, seen_path)
        return

    if requests is None:
        print("Missing 'requests'. Install it with: pip install requests")
        sys.exit(1)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    slack_webhook = os.environ.get("SLACK_WEBHOOK_URL", "").strip()

    coverage = pipeline.load_coverage_csv(str(coverage_path))
    history = pipeline.load_history_csv(str(history_path))
    if args.ticker:
        t = args.ticker.strip().upper()
        coverage = {t: coverage[t]} if t in coverage else {}
        if not coverage:
            print(f"Ticker {t} not found in {coverage_path}. Add it to coverage.csv first.")
            sys.exit(1)

    seen = load_seen_filings(seen_path)
    sess = create_nse_session()

    print(
        f"[{now_ist_str()}] Watcher started | {len(coverage)} ticker(s) | "
        f"interval={args.interval}s | dry_run={args.dry_run}"
    )

    while True:
        all_items: List[Dict[str, str]] = []
        try:
            all_items.extend(fetch_nse_announcements(sess))
        except Exception as exc:
            print(f"[{now_ist_str()}] NSE poll warning: {exc}")

        try:
            all_items.extend(fetch_bse_announcements())
        except Exception as exc:
            print(f"[{now_ist_str()}] BSE poll warning: {exc}")

        new_count = 0
        for item in all_items:
            ticker = item["ticker"]
            if ticker not in coverage:
                continue
            if not is_results_filing(item["subject"], item["desc"], item["pdf_url"]):
                continue
            fid = make_filing_id(item["source"], ticker, item["pdf_url"], item["announced_at"])
            if fid in seen:
                continue

            new_count += 1
            try:
                ok, status = process_filing(
                    item=item,
                    coverage=coverage,
                    history=history,
                    downloads_dir=downloads_dir,
                    flashes_dir=flashes_dir,
                    api_key=api_key,
                    model=args.model,
                    dry_run=args.dry_run,
                    sess=sess,
                    slack_webhook=slack_webhook,
                )
            except Exception as exc:
                ok, status = False, f"error:{exc}"
                print(f"  [ERROR] Failed processing {ticker}: {exc}")

            if ok:
                seen[fid] = {
                    "ticker": ticker,
                    "source": item["source"],
                    "pdf_url": item["pdf_url"],
                    "status": status,
                    "seen_at": now_ist_str(),
                }
                save_seen_filings(seen_path, seen)

        if new_count == 0:
            print(f"[{now_ist_str()}] Checked {len(all_items)} announcements — no new watched results.")

        if args.once:
            break
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    main()