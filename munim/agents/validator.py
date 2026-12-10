"""Validator agent: deterministic GST compliance and arithmetic. No LLM."""
from __future__ import annotations

from datetime import date, timedelta

from .. import gst
from ..models import Finding, Invoice, Severity
from .base import Manifest

MANIFEST = Manifest(
    name="validator",
    purpose="Check GSTIN checksums, tax split, rates, line maths and totals",
    reads=("structured invoice",),
    tools=(),
    limits={"money_tolerance_inr": gst.MONEY_TOLERANCE},
)


def run(inv: Invoice, our_gstin: str, today: date | None = None, partial: bool = False) -> dict:
    """partial=True: fallback parser read only header fields, so amount maths is skipped
    (and the policy gate already forces a person to review degraded runs)."""
    today = today or date.today()
    F: list[Finding] = []

    def add(code: str, sev: Severity, msg: str, **ev):
        F.append(Finding(agent="validator", code=code, severity=sev, message=msg, evidence=ev))

    ok_s, why_s = gst.validate_gstin(inv.supplier_gstin)
    if not ok_s:
        add("SUPPLIER_GSTIN_INVALID", Severity.block, f"Supplier GSTIN {inv.supplier_gstin!r}: {why_s}",
            gstin=inv.supplier_gstin)
    ok_b, why_b = gst.validate_gstin(inv.buyer_gstin)
    if not ok_b:
        add("BUYER_GSTIN_INVALID", Severity.review, f"Buyer GSTIN {inv.buyer_gstin!r}: {why_b}")
    elif inv.buyer_gstin != our_gstin:
        add("NOT_BILLED_TO_US", Severity.block, "Invoice is billed to a different GSTIN than ours "
            "(input tax credit would be lost).", billed_to=inv.buyer_gstin, ours=our_gstin)
    if inv.supplier_gstin and ok_s and inv.supplier_gstin == inv.buyer_gstin:
        add("SELF_INVOICE", Severity.block, "Supplier and buyer GSTIN are the same")

    if not gst.INVOICE_NO_RE.match(inv.invoice_no or ""):
        add("INVOICE_NO_FORMAT", Severity.review,
            "Invoice number breaks CGST Rule 46 (max 16 chars: letters, digits, '/' and '-')",
            invoice_no=inv.invoice_no)

    if inv.invoice_date is None:
        add("DATE_MISSING", Severity.review, "Invoice date not found")
    else:
        if inv.invoice_date > today + timedelta(days=1):
            add("DATE_FUTURE", Severity.block, f"Invoice dated in the future ({inv.invoice_date})")
        elif (today - inv.invoice_date).days > 365:
            add("DATE_STALE", Severity.review, f"Invoice is over a year old ({inv.invoice_date}); "
                "input tax credit window may have closed")

    # line arithmetic and rates
    line_sum = 0.0
    for i, ln in enumerate(inv.lines, 1):
        line_sum += ln.taxable_value
        if not gst.close(ln.quantity * ln.unit_price, ln.taxable_value):
            add("LINE_MATH", Severity.block,
                f"Line {i}: {ln.quantity} x {ln.unit_price} = {ln.quantity * ln.unit_price:.2f}, "
                f"invoice says {ln.taxable_value:.2f}", line=i)
        rs = gst.rate_status(ln.gst_rate, inv.invoice_date)
        if rs == "invalid":
            add("RATE_INVALID", Severity.block, f"Line {i}: {ln.gst_rate}% is not a GST rate", line=i)
        elif rs == "legacy":
            add("RATE_LEGACY", Severity.review, f"Line {i}: {ln.gst_rate}% slab was removed for most goods "
                "from 22 Sep 2025; confirm the item still attracts it", line=i)
        if ln.hsn and not gst.HSN_RE.match(ln.hsn):
            add("HSN_FORMAT", Severity.review, f"Line {i}: HSN/SAC {ln.hsn!r} is not 4/6/8 digits", line=i)
    if inv.lines and not gst.close(line_sum, inv.taxable_total):
        add("TAXABLE_TOTAL", Severity.block,
            f"Lines add up to {line_sum:.2f} but taxable total says {inv.taxable_total:.2f}")

    # tax split and amounts
    expected_tax = sum(ln.taxable_value * ln.gst_rate / 100 for ln in inv.lines)
    if ok_s and ok_b:
        split = gst.expected_tax_split(inv.supplier_gstin, inv.buyer_gstin, inv.place_of_supply)
        if split == "intra" and inv.igst > 0:
            add("WRONG_TAX_TYPE", Severity.block, "Same-state supply must charge CGST+SGST, not IGST",
                supplier_state=inv.supplier_gstin[:2], place_of_supply=inv.place_of_supply)
        if split == "inter" and (inv.cgst > 0 or inv.sgst > 0):
            add("WRONG_TAX_TYPE", Severity.block, "Inter-state supply must charge IGST, not CGST+SGST",
                supplier_state=inv.supplier_gstin[:2], place_of_supply=inv.place_of_supply)
    if inv.cgst or inv.sgst:
        if not gst.close(inv.cgst, inv.sgst):
            add("CGST_SGST_UNEQUAL", Severity.block, f"CGST {inv.cgst} and SGST {inv.sgst} must be equal")
    tax = inv.cgst + inv.sgst + inv.igst
    if inv.lines and not gst.close(tax, expected_tax, tol=max(gst.MONEY_TOLERANCE, 0.5 * len(inv.lines))):
        add("TAX_AMOUNT", Severity.block, f"Tax charged {tax:.2f} but rates imply {expected_tax:.2f}",
            charged=round(tax, 2), expected=round(expected_tax, 2))
    if not partial and not gst.close(inv.taxable_total + tax, inv.grand_total):
        add("GRAND_TOTAL", Severity.block,
            f"Taxable {inv.taxable_total:.2f} + tax {tax:.2f} = {inv.taxable_total + tax:.2f}, "
            f"but grand total says {inv.grand_total:.2f}")
    if not inv.lines and not partial:
        add("NO_LINES", Severity.review, "No line items read; line-level checks could not run")

    if inv.ifsc and not gst.IFSC_RE.match(inv.ifsc):
        add("IFSC_FORMAT", Severity.review, f"IFSC {inv.ifsc!r} has an invalid format")
    return {"findings": [f.model_dump() for f in F], "partial": partial,
            "expected_tax": round(expected_tax, 2)}
