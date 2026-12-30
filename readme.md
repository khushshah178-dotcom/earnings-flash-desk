# Sell-Side Real-Time Earnings Flash Pipeline (MVP)

An event-driven, deterministic 5-stage Python pipeline for Indian equity institutional desks (NSE/BSE Regulation 33 filings). Designed to deliver verified **Wave 1 "First Cut"** earnings flashes in under 5 minutes without letting an LLM do financial math.

## Files
- `earnings_flash_pipeline.py` — Full pipeline (page-sniper, Gemini Vision extraction hook, unit/Indian-number normalizer, accounting proof firewall, deterministic delta engine, constrained single-pass LLM summary, Slack Block Kit approval card, and HTML email builder).
- `requirements.txt` — Minimal dependencies for live PDF mode.

## Quick Start (Zero API Key Needed)
```bash
python3 earnings_flash_pipeline.py --demo
```
Runs two built-in scenarios:
1. **Scenario A (Valid ₹ Lakhs filing):** Converts `₹ Lakhs → ₹ Cr`, passes all vertical math & historical anchor checks, flags the one-off exceptional item + tax rate anomaly (`YELLOW`), and generates `flash_preview.html` + `slack_card.json`.
2. **Scenario B (Intentional unit mismatch):** Simulates misreading `₹ Lakhs` as `₹ Crores`. The Historical Anchor Check immediately fires `FAIL` (`RED`), blocking blind dispatch.

## Running Live on a Real Reg 33 PDF
```bash
pip install -r requirements.txt
export GEMINI_API_KEY="your-gemini-api-key"

python3 earnings_flash_pipeline.py \
  --pdf path/to/reg33_filing.pdf \
  --ticker WAAREEENER \
  --company "Waaree Energies Ltd" \
  --estimates estimates.json \
  --db historical_anchors.json
```

### Example `estimates.json`
```json
{
  "revenue": 1150.0,
  "ebitda": 197.0,
  "pat": 97.0,
  "ebitda_margin_pct": 17.1
}
```

### Example `historical_anchors.json`
```json
{
  "prev_year_revenue_cr": 1050.79,
  "prev_quarter_revenue_cr": 1153.85
}
```

## Production Roadmap (Next Steps)
1. **Real-Time Poller:** Add a 10–15s NSE/BSE corporate announcement poller filtered to your coverage list (`Financial Results` / `Outcome of Board Meeting`).
2. **Slack/Email Dispatch:** Wire `slack_card.json` to a Slack webhook with an interactive button handler that sends `flash_preview.html` via SMTP/SES/SendGrid upon analyst approval.
3. **Wave 2 (PPT / Release):** Trigger a second pass when the Investor Presentation or Press Release drops 10–30 minutes later for guidance, order book, and capex highlights.
4. **XBRL Reconciliation:** Later the same day when NSE/BSE XBRL Integrated Filing lands, overwrite your permanent DB cleanly and alert the desk on any PDF-vs-XBRL discrepancy.
