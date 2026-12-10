"""Demo master data: approved vendors (human-verified), purchase orders and goods receipts.

All businesses, GSTINs and bank accounts are fictional; GSTINs carry valid checksums.
"""
from __future__ import annotations

import json
import time

from .store import Store

VENDORS = [
    # gstin, name, bank, ifsc, (invoice history: count, mean)
    ("36AAFCS7712P1ZS", "Sri Sai Packaging Industries", "50200012345678", "HDFC0001234", (14, 21000.0)),
    ("29AABCT5521Q1ZT", "Tumkur Agro Foods LLP", "39012345678901", "SBIN0040512", (9, 38000.0)),
    ("27AADFR9034M1ZR", "Rashmi Kitchen Equipment", "77881122334455", "ICIC0006677", (4, 42000.0)),
    ("36BBKPS3310H1ZO", "Swachh Cleaning Supplies", "60455566677788", "UBIN0812345", (11, 6200.0)),
]
NEW_VENDOR = ("33AAGCK6620B1Z1", "Kaveri Spice Traders", "91200034567890", "IOBA0001122")

POS = [
    ("PO-2026-0412", "36AAFCS7712P1ZS", [
        {"description": "Kraft meal box 750 ml", "hsn": "4819", "quantity": 2000, "unit_price": 6.5},
        {"description": "Paper carry bag medium", "hsn": "4819", "quantity": 1000, "unit_price": 4.2}]),
    ("PO-2026-0419", "29AABCT5521Q1ZT", [
        {"description": "Sona masoori rice 25 kg", "hsn": "1006", "quantity": 40, "unit_price": 1350.0},
        {"description": "Toor dal 30 kg", "hsn": "0713", "quantity": 10, "unit_price": 3900.0}]),
    ("PO-2026-0423", "27AADFR9034M1ZR", [
        {"description": "Commercial gas range 4 burner", "hsn": "7321", "quantity": 1, "unit_price": 38500.0},
        {"description": "SS exhaust hood 6 ft", "hsn": "8414", "quantity": 1, "unit_price": 24000.0}]),
    ("PO-2026-0431", "36BBKPS3310H1ZO", [
        {"description": "Floor cleaner 5 L", "hsn": "3402", "quantity": 20, "unit_price": 210.0},
        {"description": "Dishwash liquid 5 L", "hsn": "3402", "quantity": 12, "unit_price": 260.0}]),
    ("PO-2026-0436", "33AAGCK6620B1Z1", [
        {"description": "Guntur red chilli powder 5 kg", "hsn": "0904", "quantity": 10, "unit_price": 1450.0},
        {"description": "Turmeric powder 5 kg", "hsn": "0910", "quantity": 6, "unit_price": 980.0}]),
]

# Goods actually received (note PO-0412 bags: only 600 of 1000 arrived)
GRNS = [
    ("GRN-7001", "PO-2026-0412", [{"description": "Kraft meal box 750 ml", "quantity": 2000},
                                  {"description": "Paper carry bag medium", "quantity": 600}]),
    ("GRN-7002", "PO-2026-0419", [{"description": "Sona masoori rice 25 kg", "quantity": 40},
                                  {"description": "Toor dal 30 kg", "quantity": 10}]),
    ("GRN-7003", "PO-2026-0423", [{"description": "Commercial gas range 4 burner", "quantity": 1},
                                  {"description": "SS exhaust hood 6 ft", "quantity": 1}]),
    ("GRN-7004", "PO-2026-0431", [{"description": "Floor cleaner 5 L", "quantity": 20},
                                  {"description": "Dishwash liquid 5 L", "quantity": 12}]),
    ("GRN-7005", "PO-2026-0436", [{"description": "Guntur red chilli powder 5 kg", "quantity": 10},
                                  {"description": "Turmeric powder 5 kg", "quantity": 6}]),
]


def seed(s: Store) -> None:
    if s.q("SELECT 1 FROM vendors LIMIT 1"):
        return
    now = time.time()
    for g, name, bank, ifsc, (n, mean) in VENDORS:
        sd = mean * 0.15
        s.x("INSERT INTO vendors(gstin, name, bank_account, ifsc, verified_by, verified_at, bank_verified_by, "
            "bank_verified_at, invoice_count, amount_sum, amount_sq) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (g, name, bank, ifsc, "onboarding (KYC + cancelled cheque)", now,
             "onboarding (KYC + cancelled cheque)", now, n, mean * n, (mean * mean + sd * sd) * n))
    for po, g, lines in POS:
        total = sum(l["quantity"] * l["unit_price"] for l in lines)
        s.x("INSERT INTO pos VALUES(?,?,?,?,?)", (po, g, json.dumps(lines), total, "open"))
    for grn, po, lines in GRNS:
        s.x("INSERT INTO grns VALUES(?,?,?,?)", (grn, po, json.dumps(lines), "2026-12-05"))
    s.audit("seed", "seed", None, {"vendors": len(VENDORS), "pos": len(POS)})
