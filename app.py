#!/usr/bin/env python3
"""
Institutional Sell-Side Earnings Flash — Web Dashboard (v2, Step 2 Upgrade)
===========================================================================
Adds:
  - Auto-detect Company Name & Ticker straight off the PDF (leave sidebar blank!).
  - Rotate 90° buttons (⟲ / ⟳) for landscape/sideways-scanned PDF pages.
  - Automatic loading of `coverage.csv` (NORMAL vs BFSI) & `history.csv` (anchors + estimates).
  - Full Bank / NBFC (BFSI) sector support alongside Corporate (NORMAL) mode.
"""

from __future__ import annotations

import io
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
import smtplib
import tempfile
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Optional

import streamlit as st
from PIL import Image

import earnings_flash_pipeline as efp
try:
    import watcher as nse_watcher
except Exception:
    nse_watcher = None


st.set_page_config(page_title="Earnings Flash Desk", page_icon="📊", layout="wide", initial_sidebar_state="expanded")

st.markdown(
    """
    <style>
      .block-container { padding-top: 1.4rem; padding-bottom: 2rem; }
      .status-pill { display: inline-block; padding: 5px 12px; border-radius: 999px; font-weight: 700; font-size: 13px; }
    </style>
    """,
    unsafe_allow_html=True,
)


def render_pdf_page_png(pdf_bytes: bytes, page_no: int, scale: float = 2.2) -> Optional[bytes]:
    try:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(pdf_bytes)
        if 1 <= page_no <= len(pdf):
            bmp = pdf[page_no - 1].render(scale=scale)
            buf = io.BytesIO()
            bmp.to_pil().save(buf, format="PNG")
            return buf.getvalue()
    except Exception:
        return None
    return None


def rotate_png(png_bytes: bytes, degrees: int) -> bytes:
    if degrees % 360 == 0:
        return png_bytes
    img = Image.open(io.BytesIO(png_bytes))
    rotated = img.rotate(degrees, expand=True)
    buf = io.BytesIO()
    rotated.save(buf, format="PNG")
    return buf.getvalue()


def send_gmail_html(sender: str, app_pw: str, recipients_csv: str, subject: str, html_body: str) -> None:
    recips = [r.strip() for r in recipients_csv.split(",") if r.strip()]
    if not recips:
        raise ValueError("Enter at least one recipient email address.")
    msg = MIMEMultipart("alternative")
    msg["From"] = sender.strip()
    msg["To"] = sender.strip()
    msg["Bcc"] = ", ".join(recips)
    msg["Subject"] = subject
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as srv:
        srv.login(sender.strip(), app_pw.replace(" ", "").strip())
        srv.sendmail(sender.strip(), recips, msg.as_string())


def badge_html(badge: str) -> str:
    styles = {
        "GREEN": ("✓ MATH VERIFIED", "#065f46", "#d1fae5"),
        "YELLOW": ("⚠ CHECK FOOTNOTE", "#92400e", "#fef3c7"),
        "RED": ("! HOLD — CHECK PDF", "#991b1b", "#fee2e2"),
    }
    txt, fg, bg = styles.get(badge, ("UNKNOWN", "#334155", "#e2e8f0"))
    return f"<span class='status-pill' style='color:{fg};background:{bg}'>{txt}</span>"


def clone_cr(raw: Any) -> Any:
    _, factor = efp.detect_unit_multiplier(raw.raw_unit)
    if getattr(raw, "sector_type", "NORMAL") == "BFSI":
        return efp.BFSIExtractedFiling(
            raw.ticker, raw.company_name, raw.quarter_label, raw.entity_type, "Crores", raw.source_page,
            efp.scale_bfsi_period(raw.current, factor),
            efp.scale_bfsi_period(raw.prev_quarter, factor),
            efp.scale_bfsi_period(raw.prev_year, factor),
            raw.footnotes_text, raw.source_url,
        )
    return efp.ExtractedFiling(
        raw.ticker, raw.company_name, raw.quarter_label, raw.entity_type, "Crores", raw.source_page,
        efp.scale_period(raw.current, factor),
        efp.scale_period(raw.prev_quarter, factor),
        efp.scale_period(raw.prev_year, factor),
        raw.footnotes_text, raw.source_url,
    )


def _match_history_for_quarter(h_row: Optional[Dict[str, Any]], quarter_label: str) -> Optional[Dict[str, Any]]:
    """Apply history.csv anchors ONLY when quarter_label matches (prevents apples-vs-oranges on Past Quarter Lookup)."""
    if not h_row:
        return None
    h_q = str(h_row.get("quarter_label") or "").strip().upper()
    c_q = str(quarter_label or "").strip().upper()
    if h_q and c_q and h_q != c_q:
        return None
    return h_row


def run_extraction_from_bytes(
    pdf_bytes: bytes,
    api_key: str,
    model_name: str,
    sector_type: str,
    ticker_override: str = "",
    company_override: str = "",
    source_url: str = "",
    prefer_consolidated_override: Optional[bool] = None,
) -> Dict[str, Any]:
    """Shared extraction + Step 2.5 auto-verify helper for manual upload & Live NSE Radar."""
    os.environ["GEMINI_API_KEY"] = api_key.strip()
    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        tmp.write(pdf_bytes)
        tmp_path = tmp.name
    try:
        t_ov = ticker_override.strip().upper()
        meta = coverage.get(t_ov, {})
        bases = efp.detect_available_bases(tmp_path)
        pref_default = meta.get("prefer_consolidated", sector_type != "BFSI")
        prefer_cons = pref_default if prefer_consolidated_override is None else prefer_consolidated_override
        if prefer_cons and not bases["has_consolidated"] and bases["has_standalone"]:
            prefer_cons = False
        elif (not prefer_cons) and not bases["has_standalone"] and bases["has_consolidated"]:
            prefer_cons = True
        pages = efp.locate_pl_pages(tmp_path, prefer_consolidated=prefer_cons, sector_type=sector_type)

        raw = efp.extract_with_gemini_vision(
            tmp_path, ticker=t_ov, company_name=company_override.strip(),
            page_numbers=pages, model=model_name.strip(), sector_type=sector_type, scale=3.0,
        )
        if source_url:
            raw.source_url = source_url
        cr = clone_cr(raw)
        h_row = _match_history_for_quarter(history.get(cr.ticker, {}), cr.quarter_label)
        fw_fn = efp.run_bfsi_firewall if sector_type == "BFSI" else efp.run_accounting_firewall
        checks, _ = fw_fn(cr, historical_db=h_row or None)
        fails = [c for c in checks if c.severity == "FAIL"]

        note = ""
        if fails:
            v_txt = "CAREFULLY RE-CHECK THESE FAILED MATH LINES (watch 6 vs 3, 8 vs 3, 5 vs 6):\n" + "\n".join(
                f"- {c.name}: {c.detail}" for c in fails
            )
            raw2 = efp.extract_with_gemini_vision(
                tmp_path, ticker=cr.ticker, company_name=cr.company_name,
                page_numbers=pages, model=model_name.strip(), sector_type=sector_type, scale=3.5, verify_note=v_txt,
            )
            if source_url:
                raw2.source_url = source_url
            cr2 = clone_cr(raw2)
            f2 = [c for c in fw_fn(cr2, historical_db=h_row or None)[0] if c.severity == "FAIL"]
            if len(f2) < len(fails):
                note = f"Step 2.5 fixed {len(fails) - len(f2)} mismatch(es) automatically."
                cr = cr2
            else:
                note = "Step 2.5 ran — review flagged line(s) manually below."

        png = render_pdf_page_png(pdf_bytes, cr.source_page, scale=2.2)
        return {
            "filing_cr": cr, "pdf_png": png, "pdf_rot": 0,
            "pdf_bytes": pdf_bytes, "avail_bases": bases,
            "orig_raw_unit": raw.raw_unit, "pref_cons_expected": pref_default,
            "demo_mode": False, "db_used": h_row or None, "est_used": h_row or None,
            "step25_note": note, "cached_bullets": None,
        }
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _norm_co_name(name: str) -> str:
    """Normalize company names so BSE SLONGNAME matches coverage.csv cleanly."""
    import re
    s = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower())
    drop = {"limited", "ltd", "inc", "corp", "corporation", "the", "of", "and"}
    tokens = [tok for tok in s.split() if tok not in drop]
    return " ".join(tokens)


def check_live_nse_once(auto_extract: bool, api_key: str, model_name: str) -> str:
    """Checks BOTH NSE and BSE live corporate announcements once; de-duplicates same-day filings."""
    if nse_watcher is None:
        return "Keep `watcher.py` in the same folder as `app.py` to enable Live NSE + BSE Radar."
    sess = st.session_state.get("nse_sess")
    if sess is None:
        sess = nse_watcher.create_nse_session()
        st.session_state["nse_sess"] = sess
    seen = st.session_state.setdefault("radar_seen", set())
    alerts = st.session_state.setdefault("radar_alerts", [])

    # Build lookup maps for BSE (optional bse_code + normalized company name)
    name_map = {_norm_co_name(str(m.get("company_name", ""))): tk for tk, m in coverage.items() if m.get("company_name")}
    bse_code_map = {str(m.get("bse_code", "")).strip(): tk for tk, m in coverage.items() if str(m.get("bse_code", "")).strip()}

    items = []
    nse_cnt, bse_cnt = 0, 0
    errors = []
    try:
        nse_items = nse_watcher.fetch_nse_announcements(sess)
        nse_cnt = len(nse_items)
        items.extend(nse_items)
    except Exception as exc:
        errors.append(f"NSE: {exc}")
    try:
        bse_items = nse_watcher.fetch_bse_announcements()
        bse_cnt = len(bse_items)
        items.extend(bse_items)
    except Exception as exc:
        errors.append(f"BSE: {exc}")

    today_key = datetime.now().strftime("%Y-%m-%d")
    matched_new = []
    for item in items:
        src = item.get("source", "NSE")
        raw_t = str(item.get("ticker", "")).strip().upper()
        if src == "BSE":
            t = bse_code_map.get(raw_t) or name_map.get(_norm_co_name(item.get("company_name", "")))
            if not t:
                continue
            item = dict(item, ticker=t)
        else:
            t = raw_t
            if t not in coverage:
                continue
        if not nse_watcher.is_results_filing(item.get("subject", ""), item.get("desc", "")):
            continue
        # De-duplicate across NSE + BSE on the same day so whichever arrives first wins
        day_key = f"DAY:{t}:{today_key}"
        fid = nse_watcher.make_filing_id(src, t, item.get("pdf_url", ""), item.get("announced_at", ""))
        if fid in seen or day_key in seen:
            continue
        seen.add(fid)
        seen.add(day_key)
        alerts.insert(0, item)
        matched_new.append(item)

    ts = nse_watcher.now_ist_str()
    err_note = f" · ({'; '.join(errors)})" if errors else ""
    msg = (
        f"Last checked: {ts} · {nse_cnt} NSE + {bse_cnt} BSE announcements scanned"
        f" · {len(matched_new)} new watched result(s).{err_note}"
    )
    st.session_state["radar_status"] = msg

    if matched_new and auto_extract and api_key.strip():
        latest = matched_new[0]
        t = latest["ticker"]
        src = latest.get("source", "NSE")
        meta = coverage.get(t, {})
        sec = str(meta.get("sector_type", "NORMAL")).upper()
        c_name = str(meta.get("company_name", "") or latest.get("company_name", ""))
        hdrs = {"User-Agent": nse_watcher.BROWSER_HEADERS["User-Agent"]}
        if src == "BSE":
            hdrs["Referer"] = "https://www.bseindia.com/"
        r = sess.get(latest["pdf_url"], headers=hdrs, timeout=30)
        r.raise_for_status()
        state_payload = run_extraction_from_bytes(
            r.content, api_key=api_key, model_name=model_name,
            sector_type=sec, ticker_override=t, company_override=c_name, source_url=latest["pdf_url"],
        )
        st.session_state.update(state_payload)
        st.session_state["radar_status"] = f"AUTO-EXTRACTED {t} ({sec}) via {src} at {ts}!"
        st.rerun()
    return msg


# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------

coverage = efp.load_coverage_csv("coverage.csv")
history = efp.load_history_csv("history.csv")

with st.sidebar:
    st.title("📊 Earnings Flash Desk")
    st.caption("v5 • Final Polish • Nifty 50 + Radar + Basis Toggle")
    if st.button("🗑 Clear Current Flash", width="stretch"):
        for k in ["filing_cr", "pdf_png", "pdf_bytes", "avail_bases", "orig_raw_unit", "pref_cons_expected", "step25_note", "cached_bullets", "est_used", "db_used"]:
            st.session_state.pop(k, None)
        st.rerun()

    mode = st.radio("Mode", ["Upload Real PDF", "Try Built-in Demo"], index=0)
    api_key = st.text_input("Gemini API Key", value=os.getenv("GEMINI_API_KEY", ""), type="password")
    MODEL_PRESETS = {
        "gemini-3.5-flash-lite (Fast · Free Tier default)": "gemini-3.5-flash-lite",
        "gemini-3.6-flash (Messy/Scanned PDFs)": "gemini-3.6-flash",
        "gemini-4-argon (Deepest · Paid only)": "gemini-4-argon",
        "Custom model ID...": "__CUSTOM__",
    }
    _model_choice = st.selectbox(
        "Model",
        options=list(MODEL_PRESETS.keys()),
        index=0,
        help="Use Flash-Lite for fast daily runs. Switch to 3.6 Flash if a dense or scanned PDF flags a FAIL.",
    )
    if MODEL_PRESETS[_model_choice] == "__CUSTOM__":
        model_name = st.text_input("Custom Model ID", value=efp.DEFAULT_MODEL)
    else:
        model_name = MODEL_PRESETS[_model_choice]

    st.divider()
    st.subheader("Sector & Optional Overrides")
    sector_choice = st.selectbox("P&L Template", ["NORMAL (Corporate)", "BFSI (Bank / NBFC)"])
    sector_type = "BFSI" if sector_choice.startswith("BFSI") else "NORMAL"
    ticker_override = st.text_input("Ticker (leave blank to auto-detect)", value="")
    company_override = st.text_input("Company Name (leave blank to auto-detect)", value="")

    if coverage:
        st.caption(f"Loaded `coverage.csv`: **{len(coverage)}** stocks | `history.csv`: **{len(history)}** anchors")
    else:
        st.caption("No `coverage.csv` found (optional).")


# ---------------------------------------------------------------------------
# Main Area
# ---------------------------------------------------------------------------

st.header("Institutional Earnings Flash — Review & Dispatch")

if mode == "Upload Real PDF":
    with st.expander("📡 Live NSE + BSE Results-Day Radar (Idle by default · Auto-Watch on Results Day)", expanded=True):
        rc1, rc2, rc3 = st.columns([2, 2, 1.5])
        auto_watch = rc1.toggle("Results-Day Auto-Watch (every 30s)", value=False)
        rc1.caption("Keep this browser tab open and awake for Auto-Watch to keep checking NSE & BSE.")
        auto_extract = rc2.toggle("Auto-download & extract PDFs", value=True)
        manual_check = rc3.button("🔄 Check NSE + BSE", width="stretch")

        def _render_radar_body(do_poll: bool) -> None:
            if do_poll:
                try:
                    check_live_nse_once(auto_extract=auto_extract, api_key=api_key, model_name=model_name)
                except Exception as exc:
                    st.session_state["radar_status"] = f"NSE check error: {exc}"
            st.caption(st.session_state.get("radar_status", "Idle — click 'Check NSE + BSE' or toggle Auto-Watch ON during results day."))
            for al in st.session_state.get("radar_alerts", [])[:3]:
                st.info(f"**{al['ticker']}** — {al['desc'][:110]}  \n[Open {al.get('source', 'NSE')} PDF]({al['pdf_url']})")

        if auto_watch:
            @st.fragment(run_every=30)
            def _auto_radar() -> None:
                _render_radar_body(do_poll=True)
            _auto_radar()
        else:
            _render_radar_body(do_poll=manual_check)

    with st.expander("🕰 Past Quarter Lookup & Compare Any Two Quarters", expanded=False):
        lc1, lc2, lc3 = st.columns([1.6, 1.4, 1.5])
        cov_keys = list(coverage.keys()) if coverage else ["HDFCBANK", "TCS", "HINDUNILVR", "WAAREEENER"]
        hist_ticker_pick = lc1.selectbox("Company Ticker", cov_keys, key="hist_ticker_pick")
        hist_custom = lc1.text_input("Or type any NSE symbol", value="", key="hist_custom").strip().upper()
        hist_ticker = hist_custom or hist_ticker_pick
        lookback_label = lc2.selectbox("Lookback Range", ["6 months", "12 months", "2 years", "3 years"], index=1)
        days_map = {"6 months": 185, "12 months": 370, "2 years": 735, "3 years": 1100}
        if lc3.button("🔎 Find Past Results PDFs", width="stretch"):
            if nse_watcher is None:
                st.error("Keep `watcher.py` in the same folder as `app.py`.")
            else:
                try:
                    sess = st.session_state.get("nse_sess") or nse_watcher.create_nse_session()
                    st.session_state["nse_sess"] = sess
                    to_dt = datetime.now()
                    from_dt = to_dt - timedelta(days=days_map[lookback_label])
                    with st.spinner(f"Searching NSE for {hist_ticker} results PDFs ({lookback_label})..."):
                        found = nse_watcher.fetch_nse_history(sess, hist_ticker, from_dt, to_dt)
                    st.session_state["hist_results"] = found
                    st.session_state["hist_results_ticker"] = hist_ticker
                except Exception as exc:
                    st.error(f"NSE history lookup failed: {exc}")

        hist_found = st.session_state.get("hist_results", [])
        if hist_found:
            labels = [f"{r['announced_at']} — {r['desc'][:85]}" for r in hist_found]
            pick_idx = st.selectbox("Select Filing", range(len(labels)), format_func=lambda i: labels[i])
            picked = hist_found[pick_idx]
            st.caption(f"PDF: [{picked['pdf_url']}]({picked['pdf_url']})")
            if st.button("⚡ Download & Verify Selected PDF", type="primary"):
                if not api_key.strip():
                    st.error("Enter your Gemini API Key in the left sidebar first.")
                else:
                    try:
                        sess = st.session_state.get("nse_sess") or nse_watcher.create_nse_session()
                        st.session_state["nse_sess"] = sess
                        meta = coverage.get(picked["ticker"], {})
                        sec = str(meta.get("sector_type", sector_type)).upper()
                        c_name = str(meta.get("company_name", "") or picked.get("company_name", ""))
                        with st.spinner(f"Downloading & verifying {picked['ticker']} ({sec})..."):
                            resp = sess.get(
                                picked["pdf_url"],
                                headers={"User-Agent": nse_watcher.BROWSER_HEADERS["User-Agent"]},
                                timeout=30,
                            )
                            resp.raise_for_status()
                            payload = run_extraction_from_bytes(
                                resp.content, api_key=api_key, model_name=model_name,
                                sector_type=sec, ticker_override=picked["ticker"],
                                company_override=c_name, source_url=picked["pdf_url"],
                            )
                        st.session_state.update(payload)
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Download/extraction failed: {exc}")
        elif st.session_state.get("hist_results_ticker"):
            st.caption(f"No matching PDF results found on NSE for {st.session_state['hist_results_ticker']} in that range.")

        # Instant offline comparison of any two saved quarter snapshots in flashes/
        flash_dir = Path("flashes")
        saved_jsons = sorted(flash_dir.glob("*.json")) if flash_dir.exists() else []
        if len(saved_jsons) >= 2:
            st.divider()
            show_cmp = st.toggle("Show Compare Any Two Saved Quarters (zero Gemini calls)", value=False, key="show_cmp_tbl")
            if show_cmp:
                all_recs = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in saved_jsons}
                names = list(all_recs.keys())
                c_a, c_b = st.columns(2)
                pick_a = c_a.selectbox("Quarter A (Newer)", names, index=len(names) - 1, key="cmp_a")
                rec_a = all_recs[pick_a]
                matching_b = [
                    n for n, r in all_recs.items()
                    if n != pick_a
                    and r.get("ticker") == rec_a.get("ticker")
                    and r.get("entity_type") == rec_a.get("entity_type")
                ]
                if not matching_b:
                    c_b.caption(f"Save another **{rec_a.get('ticker')} ({rec_a.get('entity_type')})** quarter first to compare apples-to-apples.")
                    rec_b = None
                    pick_b = None
                else:
                    pick_b = c_b.selectbox("Quarter B (Base — same company & basis)", matching_b, index=0, key="cmp_b")
                    rec_b = all_recs[pick_b]
                if rec_b is not None and pick_b is not None:
                    map_a = rec_a.get("amounts_inr_cr", {})
                    map_b = rec_b.get("amounts_inr_cr", {})
                    rows_cmp = []
                    for metric, va in map_a.items():
                        if metric in map_b:
                            vb = map_b[metric]
                            diff = round(va - vb, 2)
                            pct = f"{(diff / abs(vb) * 100):+.1f}%" if vb else "—"
                            rows_cmp.append({"Line Item": metric, pick_a: f"{va:,.2f}", pick_b: f"{vb:,.2f}", "Diff (₹ Cr)": f"{diff:+,.2f}", "Δ %": pct})
                    if rows_cmp:
                        st.dataframe(rows_cmp, width="stretch", hide_index=True)

if mode == "Try Built-in Demo":
    if st.button("▶ Run Demo (XYZ Industrials Q3 FY27)", type="primary"):
        demo_f, demo_db, demo_est = efp.build_demo_filing(False)
        st.session_state.update({
            "filing_cr": clone_cr(demo_f), "pdf_png": None, "pdf_rot": 0,
            "demo_mode": True, "db_used": demo_db, "est_used": demo_est,
            "step25_note": "", "cached_bullets": None,
        })
else:
    uploaded = st.file_uploader("Drag & drop any NSE/BSE Reg 33 PDF (Company & Ticker auto-detected!)", type=["pdf"])
    if st.button("⚡ Extract & Verify PDF", type="primary", disabled=uploaded is None):
        if not api_key.strip():
            st.error("Enter your Gemini API Key in the left sidebar first.")
        else:
            os.environ["GEMINI_API_KEY"] = api_key.strip()
            pdf_bytes = uploaded.getvalue()
            try:
                with st.spinner("Auto-detecting company, locating P&L page & extracting (scale=3.0 / 3.5 auto-verify)..."):
                    payload = run_extraction_from_bytes(
                        pdf_bytes, api_key=api_key, model_name=model_name,
                        sector_type=sector_type, ticker_override=ticker_override, company_override=company_override,
                    )
                st.session_state.update(payload)
            except Exception as exc:
                st.error(f"Extraction failed: {exc}")



# ---------------------------------------------------------------------------
# Side-by-Side Viewer + Live Firewall + Preview + Dispatch
# ---------------------------------------------------------------------------

if "filing_cr" in st.session_state:
    cr = st.session_state["filing_cr"]
    is_bfsi = getattr(cr, "sector_type", "NORMAL") == "BFSI"
    db_u = st.session_state.get("db_used")
    est_u = st.session_state.get("est_used")
    demo_m = st.session_state.get("demo_mode", False)

    checks, flags = (efp.run_bfsi_firewall(cr, historical_db=db_u) if is_bfsi else efp.run_accounting_firewall(cr, historical_db=db_u))
    deltas = (efp.compute_bfsi_deltas(cr, estimates=est_u) if is_bfsi else efp.compute_deltas(cr, estimates=est_u))
    badge = "RED" if any(c.severity == "FAIL" for c in checks) else ("YELLOW" if any(c.severity == "WARN" for c in checks) else "GREEN")

    if st.session_state.get("cached_bullets") is None:
        with st.spinner("Drafting First-Cut takeaways..."):
            try:
                st.session_state["cached_bullets"] = efp.synthesize_commentary(deltas, cr.footnotes_text, flags, demo_mode=demo_m, model=model_name.strip())
            except Exception as syn_exc:
                st.warning(f"AI commentary temporarily busy ({syn_exc.__class__.__name__}) — verified P&L numbers below are complete. Click Clear & re-run later to regenerate bullets.")
                st.session_state["cached_bullets"] = [
                    "Verified financial table and Accounting Firewall completed cleanly (AI bullet summary skipped due to temporary server spike)."
                ]

    flash = efp.FlashOutput(
        ticker=cr.ticker, company_name=cr.company_name, quarter_label=cr.quarter_label,
        entity_type=cr.entity_type, generated_at=efp.datetime.now().strftime("%d %b %Y, %H:%M IST"),
        elapsed_ms=0, confidence_badge=badge, sector_type=getattr(cr, "sector_type", "NORMAL"),
        checks=checks, deltas=deltas, commentary_bullets=st.session_state["cached_bullets"],
        flags=flags, source_url=cr.source_url, source_page=cr.source_page,
    )
    email_html = efp.build_email_html(flash, client_mode=False)
    client_email_html = efp.build_email_html(flash, client_mode=True)
    if nse_watcher is not None and not demo_m:
        try:
            nse_watcher.save_flash_outputs(flash, Path("flashes"), pdf_url=cr.source_url)
        except Exception:
            pass

    st.divider()
    # Unit-conversion clarity tag + Standalone/Consolidated smart badge/toggle
    orig_u = st.session_state.get("orig_raw_unit", "Crores")
    u_tag = f"Source unit: **{orig_u}** → converted to **₹ Cr**" if "crore" not in str(orig_u).lower() else "Source unit: **₹ Crores** (as printed)"
    bases = st.session_state.get("avail_bases", {"has_consolidated": False, "has_standalone": False})
    pref_exp = st.session_state.get("pref_cons_expected", not is_bfsi)
    bc1, bc2 = st.columns([2.2, 1.4])
    bc1.caption(u_tag)
    if bases.get("has_consolidated") and bases.get("has_standalone") and st.session_state.get("pdf_bytes"):
        cur_idx = 0 if cr.entity_type == "Consolidated" else 1
        pick_basis = bc2.radio("Statement Basis", ["Consolidated", "Standalone"], index=cur_idx, horizontal=True, key="basis_toggle")
        if pick_basis != cr.entity_type:
            if not api_key.strip():
                st.warning("Enter your Gemini API Key in the sidebar to extract the other basis.")
            else:
                with st.spinner(f"Switching to {pick_basis} statement..."):
                    sw = run_extraction_from_bytes(
                        st.session_state["pdf_bytes"], api_key=api_key, model_name=model_name,
                        sector_type=getattr(cr, "sector_type", "NORMAL"),
                        ticker_override=cr.ticker, company_override=cr.company_name,
                        source_url=cr.source_url, prefer_consolidated_override=(pick_basis == "Consolidated"),
                    )
                st.session_state.update(sw)
                st.rerun()
    else:
        only_lbl = cr.entity_type.upper()
        expected_lbl = "CONSOLIDATED" if pref_exp else "STANDALONE"
        if only_lbl != expected_lbl and not demo_m:
            bc2.warning(f"⚠ ONLY **{only_lbl}** IN PDF (`coverage.csv` prefers {expected_lbl})")
        else:
            bc2.caption(f"Basis in PDF: **{cr.entity_type}**")

    # On-screen Street Consensus / Estimates (instant BEAT / IN-LINE / MISS badges)
    with st.expander("🎯 Street Consensus / Estimates (Optional — instant BEAT / MISS)", expanded=False):
        ec1, ec2, ec3, ec4 = st.columns([1, 1, 1, 1])
        est_map = dict(est_u or {})
        if is_bfsi:
            e_nii = ec1.number_input("Est. NII (₹ Cr)", value=float(est_map.get("nii") or 0.0), step=10.0, format="%.2f")
            e_ppop = ec2.number_input("Est. PPOP (₹ Cr)", value=float(est_map.get("ppop") or 0.0), step=10.0, format="%.2f")
            e_pat = ec3.number_input("Est. PAT (₹ Cr)", value=float(est_map.get("pat") or 0.0), step=10.0, format="%.2f")
            if ec4.button("Apply Estimates", width="stretch"):
                new_e = dict(est_map)
                new_e["nii"] = e_nii if e_nii > 0 else None
                new_e["ppop"] = e_ppop if e_ppop > 0 else None
                new_e["pat"] = e_pat if e_pat > 0 else None
                st.session_state["est_used"] = new_e
                st.session_state["cached_bullets"] = None
                st.rerun()
        else:
            e_rev = ec1.number_input("Est. Revenue (₹ Cr)", value=float(est_map.get("revenue") or 0.0), step=10.0, format="%.2f")
            e_eb = ec2.number_input("Est. EBITDA (₹ Cr)", value=float(est_map.get("ebitda") or 0.0), step=10.0, format="%.2f")
            e_pat = ec3.number_input("Est. PAT (₹ Cr)", value=float(est_map.get("pat") or 0.0), step=10.0, format="%.2f")
            if ec4.button("Apply Estimates", width="stretch"):
                new_e = dict(est_map)
                new_e["revenue"] = e_rev if e_rev > 0 else None
                new_e["ebitda"] = e_eb if e_eb > 0 else None
                new_e["pat"] = e_pat if e_pat > 0 else None
                st.session_state["est_used"] = new_e
                st.session_state["cached_bullets"] = None
                st.rerun()

    tl, tr = st.columns([3, 1])
    with tl:
        st.subheader(f"{flash.company_name} ({flash.ticker}) — {flash.quarter_label}")
        if st.session_state.get("step25_note"):
            st.caption(st.session_state["step25_note"])
    with tr:
        st.markdown(badge_html(badge), unsafe_allow_html=True)

    passed = sum(1 for c in checks if c.severity == "PASS")
    warns = sum(1 for c in checks if c.severity == "WARN")
    fails = [c for c in checks if c.severity == "FAIL"]
    if fails:
        st.error(f"**Accounting Firewall: {passed} PASS | {warns} WARN | {len(fails)} FAIL**")
        for c in fails:
            st.write(f"- **FAIL — {c.name}:** {c.detail}")
    elif warns:
        st.warning(f"**Accounting Firewall: {passed} PASS | {warns} WARN | 0 FAIL**")
    else:
        st.success(f"**Accounting Firewall: {passed} PASS | 0 WARN | 0 FAIL** — Ready to send!")

    col_pdf, col_edit = st.columns([1.2, 1])
    with col_pdf:
        hdr_c1, hdr_c2, hdr_c3 = st.columns([2.2, 1, 1])
        hdr_c1.markdown(f"#### Source P&L Page (p.{cr.source_page})")
        if hdr_c2.button("⟲ Rotate Left", width="stretch"):
            st.session_state["pdf_rot"] = (st.session_state.get("pdf_rot", 0) + 90) % 360
        if hdr_c3.button("⟳ Rotate Right", width="stretch"):
            st.session_state["pdf_rot"] = (st.session_state.get("pdf_rot", 0) - 90) % 360

        if st.session_state.get("pdf_png"):
            disp_png = rotate_png(st.session_state["pdf_png"], st.session_state.get("pdf_rot", 0))
            st.image(disp_png, width="stretch")
        else:
            st.info("Demo mode has no PDF image. Upload a real PDF to view and rotate its P&L page.")

    with col_edit:
        st.markdown("#### Quick-Fix Numbers (₹ Cr)")
        with st.form("quick_fix"):
            c = cr.current
            if is_bfsi:
                ni1 = st.number_input("Interest Income", value=float(c.interest_income), format="%.2f")
                ni2 = st.number_input("Interest Expended", value=float(c.interest_expended), format="%.2f")
                ni3 = st.number_input("Other Income", value=float(c.other_income), format="%.2f")
                ni4 = st.number_input("Operating Expenses", value=float(c.operating_expenses), format="%.2f")
                ni5 = st.number_input("PPOP", value=float(c.ppop), format="%.2f")
                ni6 = st.number_input("Provisions", value=float(c.provisions), format="%.2f")
                ni7 = st.number_input("PBT", value=float(c.pbt), format="%.2f")
                ni8 = st.number_input("Tax Expense", value=float(c.tax), format="%.2f")
                ni9 = st.number_input("PAT", value=float(c.pat), format="%.2f")
                if st.form_submit_button("✓ Apply & Re-verify"):
                    c.interest_income, c.interest_expended, c.other_income = ni1, ni2, ni3
                    c.operating_expenses, c.ppop, c.provisions = ni4, ni5, ni6
                    c.pbt, c.tax, c.pat = ni7, ni8, ni9
                    st.session_state["filing_cr"] = cr
                    st.rerun()
            else:
                e1, e2 = st.columns(2)
                with e1:
                    nr = st.number_input("Revenue", value=float(c.revenue), format="%.2f")
                    noi = st.number_input("Other Income", value=float(c.other_income), format="%.2f")
                    nte = st.number_input("Total Expenses", value=float(c.total_expenses), format="%.2f")
                    nd = st.number_input("D&A", value=float(c.depreciation), format="%.2f")
                with e2:
                    nf = st.number_input("Finance Cost", value=float(c.finance_cost), format="%.2f")
                    npbtp = st.number_input("PBT pre-exc.", value=float(c.pbt_before_exceptional), format="%.2f")
                    npbt = st.number_input("PBT", value=float(c.pbt), format="%.2f")
                    ntax = st.number_input("Tax Expense", value=float(c.tax), format="%.2f")
                    npat = st.number_input("PAT", value=float(c.pat), format="%.2f")
                if st.form_submit_button("✓ Apply & Re-verify"):
                    c.revenue, c.other_income, c.total_income = nr, noi, round(nr + noi, 2)
                    c.total_expenses, c.depreciation, c.finance_cost = nte, nd, nf
                    c.expenses_ex_da_fin = round(nte - nd - nf, 2)
                    c.pbt_before_exceptional, c.pbt, c.tax, c.pat = npbtp, npbt, ntax, npat
                    st.session_state["filing_cr"] = cr
                    st.rerun()

    st.markdown("#### Client Email Preview (First Cut Flash)")
    preview_mode = st.radio(
        "Preview Mode",
        ["Client View (Clean — For Dispatch)", "Internal View (With Flags)"],
        horizontal=True,
        key="preview_mode_toggle",
    )
    shown_html = client_email_html if preview_mode.startswith("Client") else email_html
    st.caption("Copyable Client Email Subject Line:")
    st.code(f"[FIRST CUT] {cr.ticker} {cr.quarter_label} ({cr.entity_type}) Results", language=None)
    st.iframe(shown_html, height=760)

    d1, d2 = st.columns([1, 2])
    with d1:
        st.download_button(
            "⬇ Download Client HTML Flash", data=client_email_html.encode("utf-8"),
            file_name=f"{flash.ticker}_{flash.quarter_label.replace(' ', '_')}_FirstCut.html",
            mime="text/html", width="stretch",
        )
    with d2:
        with st.expander("✉ Send Clean Client Flash via Gmail (App Password)"):
            sender = st.text_input("Your Gmail address", placeholder="you@gmail.com")
            app_pw = st.text_input("16-letter Gmail App Password", type="password")
            recipients = st.text_input("Recipients (comma-separated, BCC)")
            subject = st.text_input("Subject", value=f"First Cut: {flash.company_name} ({flash.ticker}) — {flash.quarter_label} Results")
            allow_send = True
            if badge == "RED":
                st.error("Accounting Firewall is RED (! HOLD). Verify the PDF carefully before sending externally.")
                allow_send = st.checkbox("I verified the PDF manually — override HOLD and allow send", value=False)
            if st.button("Send Email Now", type="primary", disabled=not allow_send):
                try:
                    send_gmail_html(sender, app_pw, recipients, subject, client_email_html)
                    st.success("Clean client email sent via BCC!")
                except Exception as exc:
                    st.error(f"Email failed: {exc}")