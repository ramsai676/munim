"""Matcher agent: three-way match of invoice vs purchase order vs goods receipt (GRN)."""
from __future__ import annotations

import json
from difflib import SequenceMatcher

from ..models import Finding, Invoice, Severity
from .base import Manifest, ToolBox

MANIFEST = Manifest(
    name="matcher",
    purpose="Three-way match: invoice vs purchase order vs goods received",
    reads=("structured invoice", "purchase orders", "goods receipts"),
    tools=("po_db.read",),
    limits={"price_tolerance_pct": 2.0, "total_tolerance_pct": 2.0},
)


def _key(desc: str) -> str:
    return " ".join(desc.lower().split())


def _best(line_desc: str, line_hsn: str | None, candidates: list[dict]) -> dict | None:
    if line_hsn:
        same = [c for c in candidates if c.get("hsn") == line_hsn]
        if len(same) == 1:
            return same[0]
        candidates = same or candidates
    scored = [(SequenceMatcher(None, _key(line_desc), _key(c["description"])).ratio(), c) for c in candidates]
    scored.sort(key=lambda x: -x[0])
    return scored[0][1] if scored and scored[0][0] >= 0.6 else None


def run(inv: Invoice, tools: ToolBox) -> dict:
    db = tools["po_db.read"]
    F: list[Finding] = []
    tol_p = MANIFEST.limits["price_tolerance_pct"] / 100
    matched: list[dict] = []

    def add(code, sev, msg, **ev):
        F.append(Finding(agent="matcher", code=code, severity=sev, message=msg, evidence=ev))

    if not inv.po_number:
        add("NO_PO", Severity.review, "No purchase order quoted; spend was not pre-approved")
        return {"findings": [f.model_dump() for f in F], "lines": matched, "po": None}
    po = db.po(inv.po_number)
    if not po:
        add("PO_NOT_FOUND", Severity.review, f"PO {inv.po_number} does not exist in our records")
        return {"findings": [f.model_dump() for f in F], "lines": matched, "po": None}
    if inv.supplier_gstin and po["supplier_gstin"] != inv.supplier_gstin:
        add("PO_OTHER_SUPPLIER", Severity.block, f"PO {inv.po_number} was raised on a different supplier",
            po_supplier=po["supplier_gstin"])
    if po["status"] == "closed":
        add("PO_CLOSED", Severity.review, f"PO {inv.po_number} is already closed / fully invoiced")
    po_lines = json.loads(po["lines"])
    received: dict[str, float] = {}
    for g in db.grns(inv.po_number):
        for gl in json.loads(g["lines"]):
            received[_key(gl["description"])] = received.get(_key(gl["description"]), 0) + float(gl["quantity"])
    if not received:
        add("NO_GRN", Severity.review, "Nothing has been recorded as received against this PO yet")

    for i, ln in enumerate(inv.lines, 1):
        pl = _best(ln.description, ln.hsn, po_lines)
        if not pl:
            add("LINE_NOT_ON_PO", Severity.review, f"Line {i} ({ln.description[:40]}) is not on the PO", line=i)
            continue
        row = {"line": i, "po_line": pl["description"], "po_price": pl["unit_price"],
               "inv_price": ln.unit_price, "inv_qty": ln.quantity,
               "received": received.get(_key(pl["description"]), 0.0)}
        matched.append(row)
        if ln.unit_price > pl["unit_price"] * (1 + tol_p):
            add("PRICE_ABOVE_PO", Severity.review,
                f"Line {i}: billed at {ln.unit_price:.2f}, PO price {pl['unit_price']:.2f}", line=i,
                pct=round((ln.unit_price / pl["unit_price"] - 1) * 100, 1))
        if received and ln.quantity > row["received"] + 1e-9:
            add("QTY_NOT_RECEIVED", Severity.review,
                f"Line {i}: billed {ln.quantity:g}, only {row['received']:g} received", line=i)
    if inv.taxable_total > float(po["total"]) * (1 + MANIFEST.limits["total_tolerance_pct"] / 100):
        add("OVER_PO_VALUE", Severity.review,
            f"Taxable value {inv.taxable_total:.2f} exceeds PO value {float(po['total']):.2f}")
    return {"findings": [f.model_dump() for f in F], "lines": matched, "po": inv.po_number}
