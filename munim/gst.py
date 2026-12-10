"""Deterministic Indian GST rules. No LLM in this file.

Everything here is pure and unit-tested: the agents may *propose* values,
but these functions decide whether the numbers are internally consistent.
"""
from __future__ import annotations

import re
from datetime import date

CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

STATE_CODES = {
    "01": "Jammu and Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh",
    "05": "Uttarakhand", "06": "Haryana", "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh",
    "10": "Bihar", "11": "Sikkim", "12": "Arunachal Pradesh", "13": "Nagaland", "14": "Manipur",
    "15": "Mizoram", "16": "Tripura", "17": "Meghalaya", "18": "Assam", "19": "West Bengal",
    "20": "Jharkhand", "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh", "24": "Gujarat",
    "25": "Daman and Diu", "26": "Dadra and Nagar Haveli and Daman and Diu", "27": "Maharashtra",
    "28": "Andhra Pradesh (old)", "29": "Karnataka", "30": "Goa", "31": "Lakshadweep", "32": "Kerala",
    "33": "Tamil Nadu", "34": "Puducherry", "35": "Andaman and Nicobar Islands", "36": "Telangana",
    "37": "Andhra Pradesh", "38": "Ladakh", "97": "Other Territory",
}

# Rates notified after the GST rate rationalisation of 22 Sep 2025 (5/18/40 main slabs)
# plus special rates (precious metals, rough diamonds, etc.).
CURRENT_RATES = {0.0, 0.1, 0.25, 1.5, 3.0, 5.0, 18.0, 40.0}
LEGACY_RATES = {12.0, 28.0}
RATE_CHANGE_DATE = date(2025, 9, 22)

GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
INVOICE_NO_RE = re.compile(r"^[A-Za-z0-9/\-]{1,16}$")  # CGST Rule 46(b)
HSN_RE = re.compile(r"^[0-9]{4}([0-9]{2}){0,2}$")      # 4, 6 or 8 digits
IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")

MONEY_TOLERANCE = 1.00  # rupees; invoices round to the nearest rupee


def gstin_checksum(first14: str) -> str:
    total = 0
    for i, ch in enumerate(first14):
        product = CHARSET.index(ch) * (1 if i % 2 == 0 else 2)
        total += product // 36 + product % 36
    return CHARSET[(36 - total % 36) % 36]


def validate_gstin(gstin: str | None) -> tuple[bool, str]:
    if not gstin:
        return False, "missing"
    g = gstin.strip().upper()
    if not GSTIN_RE.match(g):
        return False, "bad format"
    if g[:2] not in STATE_CODES:
        return False, f"unknown state code {g[:2]}"
    if gstin_checksum(g[:14]) != g[14]:
        return False, "checksum mismatch"
    return True, "ok"


def state_of(gstin: str) -> str:
    return gstin.strip().upper()[:2]


def expected_tax_split(supplier_gstin: str, buyer_gstin: str, place_of_supply: str | None) -> str:
    """'intra' -> CGST+SGST, 'inter' -> IGST. Place of supply wins when given."""
    pos = (place_of_supply or state_of(buyer_gstin))[:2]
    return "intra" if state_of(supplier_gstin) == pos else "inter"


def rate_status(rate: float, invoice_date: date | None) -> str:
    r = round(float(rate), 2)
    if r in CURRENT_RATES:
        return "ok"
    if r in LEGACY_RATES:
        if invoice_date and invoice_date >= RATE_CHANGE_DATE:
            return "legacy"  # 12%/28% after 22 Sep 2025: allowed only for a few items, needs a look
        return "ok"
    return "invalid"


def close(a: float, b: float, tol: float = MONEY_TOLERANCE) -> bool:
    return abs(float(a) - float(b)) <= tol
