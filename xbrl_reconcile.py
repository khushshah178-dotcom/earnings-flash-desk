#!/usr/bin/env python3
"""
xbrl_reconcile.py — Same-Day XBRL vs. PDF Flash Reconciler (Step 3 Audit)
-------------------------------------------------------------------------
Compares the machine-readable NSE/BSE Ind AS XBRL filing (XML) arriving
later the same day against the JSON snapshot exported by watcher.py.

Zero extra packages required (uses Python's built-in xml.etree.ElementTree).

Usage (Windows PowerShell):
    python xbrl_reconcile.py --demo-test
    python xbrl_reconcile.py --json flashes/HINDUNILVR_Q2_FY27.json --xbrl path/to/filing.xml
"""

from __future__ import annotations

import argparse
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Tuple

# Common Ind AS / NSE-BSE XBRL tag local-names mapped to our flash row labels
TAG_TO_LABEL: Dict[str, str] = {
    "RevenueFromOperations": "Revenue from Ops",
    "OtherIncome": "Other Income",
    "DepreciationDepletionAndAmortisationExpense": "Depreciation & Amort.",
    "FinanceCosts": "Finance Costs",
    "ProfitBeforeExceptionalItemsAndTax": "PBT (pre-exceptional)",
    "ProfitBeforeTax": "PBT",
    "TaxExpense": "Tax Expense",
    "ProfitLossForPeriod": "PAT (Reported)",
    "ProfitLossForThePeriod": "PAT (Reported)",
}


def strip_ns(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def detect_unit_divisor(xml_text: str) -> float:
    """Convert raw XBRL values (often in Lakhs or INR) into INR Crores."""
    low = xml_text.lower()
    if "lakhs" in low or "lakh" in low:
        return 100.0
    if "millions" in low or "million" in low:
        return 10.0
    return 1.0


def parse_xbrl_amounts(xml_path: Path, unit_divisor: float = 0.0) -> Dict[str, float]:
    xml_text = xml_path.read_text(encoding="utf-8", errors="replace")
    divisor = unit_divisor if unit_divisor > 0 else detect_unit_divisor(xml_text)
    root = ET.fromstring(xml_text)

    found: Dict[str, float] = {}
    for elem in root.iter():
        local = strip_ns(elem.tag)
        label = TAG_TO_LABEL.get(local)
        if not label or label in found:
            continue
        raw = (elem.text or "").strip().replace(",", "")
        if not raw:
            continue
        try:
            val = float(raw) / divisor
            found[label] = round(val, 2)
        except ValueError:
            continue
    return found


def reconcile(
    pdf_amounts: Dict[str, float],
    xbrl_amounts: Dict[str, float],
    tolerance_cr: float = 0.05,
) -> List[Tuple[str, float, float, float, str]]:
    rows: List[Tuple[str, float, float, float, str]] = []
    for label, xbrl_val in xbrl_amounts.items():
        if label not in pdf_amounts:
            continue
        pdf_val = float(pdf_amounts[label])
        diff = round(pdf_val - xbrl_val, 2)
        status = "MATCH" if abs(diff) <= tolerance_cr else "DIFF"
        rows.append((label, pdf_val, xbrl_val, diff, status))
    return rows


def print_report(rows: List[Tuple[str, float, float, float, str]]) -> int:
    print(f"{'Line Item':<26} {'PDF Flash':>12} {'XBRL (Cr)':>12} {'Diff (Cr)':>10} {'Status':>8}")
    print("-" * 74)
    diffs = 0
    for label, pdf_val, xbrl_val, diff, status in rows:
        if status == "DIFF":
            diffs += 1
        print(f"{label:<26} {pdf_val:>12.2f} {xbrl_val:>12.2f} {diff:>10.2f} {status:>8}")
    print("-" * 74)
    print(f"Summary: {len(rows) - diffs} MATCH | {diffs} DIFF")
    return diffs


def run_demo_test() -> None:
    sample_xml = """<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:ind-as="http://www.bseindia.com/xbrl/indas">
  <ind-as:LevelOfRoundingUsedInFinancialStatements>Lakhs</ind-as:LevelOfRoundingUsedInFinancialStatements>
  <ind-as:RevenueFromOperations>1822600</ind-as:RevenueFromOperations>
  <ind-as:OtherIncome>16000</ind-as:OtherIncome>
  <ind-as:DepreciationDepletionAndAmortisationExpense>36300</ind-as:DepreciationDepletionAndAmortisationExpense>
  <ind-as:FinanceCosts>7400</ind-as:FinanceCosts>
  <ind-as:ProfitBeforeExceptionalItemsAndTax>381200</ind-as:ProfitBeforeExceptionalItemsAndTax>
  <ind-as:TaxExpense>101800</ind-as:TaxExpense>
  <ind-as:ProfitLossForPeriod>279600</ind-as:ProfitLossForPeriod>
</xbrli:xbrl>
"""
    tmp_xml = Path("_demo_hul_xbrl.xml")
    tmp_xml.write_text(sample_xml, encoding="utf-8")
    try:
        xbrl_vals = parse_xbrl_amounts(tmp_xml)
        pdf_vals = {
            "Revenue from Ops": 18226.00,
            "Other Income": 160.00,
            "Depreciation & Amort.": 363.00,
            "Finance Costs": 74.00,
            "PBT (pre-exceptional)": 3812.00,
            "Tax Expense": 1018.00,
            "PAT (Reported)": 2796.00,
        }
        rows = reconcile(pdf_vals, xbrl_vals)
        diffs = print_report(rows)
        assert len(rows) == 7 and diffs == 0, f"Expected 7 MATCH, got {rows}"
        print("XBRL RECONCILE DEMO-TEST PASSED!")
    finally:
        tmp_xml.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Reconcile PDF Flash JSON vs. NSE/BSE XBRL XML")
    parser.add_argument("--json", help="Path to flashes/<TICKER>_<QUARTER>.json")
    parser.add_argument("--xbrl", help="Path to NSE/BSE XBRL .xml file")
    parser.add_argument("--divisor", type=float, default=0.0, help="Override unit divisor (e.g. 100 for Lakhs)")
    parser.add_argument("--tolerance", type=float, default=0.05, help="Allowed rounding diff in INR Cr")
    parser.add_argument("--demo-test", action="store_true", help="Run built-in HUL reconciliation test")
    args = parser.parse_args()

    if args.demo_test:
        run_demo_test()
        return

    if not args.json or not args.xbrl:
        parser.error("Provide both --json and --xbrl (or run with --demo-test).")

    rec = json.loads(Path(args.json).read_text(encoding="utf-8"))
    pdf_amounts = rec.get("amounts_inr_cr", {})
    xbrl_amounts = parse_xbrl_amounts(Path(args.xbrl), unit_divisor=args.divisor)
    rows = reconcile(pdf_amounts, xbrl_amounts, tolerance_cr=args.tolerance)
    print_report(rows)


if __name__ == "__main__":
    main()