"""Risk agent: duplicates, bank-detail fraud, unknown vendors, amount anomalies.

Bank-detail substitution ("we changed banks, please pay this account") is the most common
invoice fraud against small businesses. Payment details are therefore only ever taken from
human-verified vendor memory, and any difference on the invoice blocks the payment.
"""
from __future__ import annotations

from ..models import Finding, Invoice, Severity
from .base import Manifest, ToolBox

MANIFEST = Manifest(
    name="risk",
    purpose="Find duplicates, payment-detail changes, unknown vendors and unusual amounts; "
            "send learned vendor facts to the memory gate",
    reads=("structured invoice", "ledger", "verified vendor memory"),
    tools=("ledger.read", "vendor_memory.read", "vendor_memory.propose"),
    writes=("memory_proposals (via gate only)",),
    limits={"anomaly_z": 3.0, "near_duplicate_days": 7},
)


def run(inv: Invoice, run_id: str, file_sha: str, doc_text: str, tools: ToolBox,
        sha_seen_in: list[str]) -> dict:
    led, mem = tools["ledger.read"], tools["vendor_memory.read"]
    F: list[Finding] = []

    def add(code, sev, msg, **ev):
        F.append(Finding(agent="risk", code=code, severity=sev, message=msg, evidence=ev))

    if sha_seen_in:
        add("DUPLICATE_FILE", Severity.block, "This exact file was already submitted", runs=sha_seen_in)
    g = inv.supplier_gstin
    if g:
        same = led.same_invoice(g, inv.invoice_no, run_id)
        if same:
            add("DUPLICATE_INVOICE", Severity.block,
                f"Invoice {inv.invoice_no} from this supplier is already in the ledger",
                runs=[r["run_id"] for r in same])
        else:
            near = led.near_duplicates(g, inv.grand_total, str(inv.invoice_date) if inv.invoice_date else None, run_id)
            if near:
                add("POSSIBLE_DUPLICATE", Severity.review,
                    "Same supplier, same amount within 7 days under a different invoice number",
                    others=[{"run": r["run_id"], "invoice_no": r["invoice_no"]} for r in near])
    v = mem.vendor(g) if g else None
    if not v:
        add("NEW_VENDOR", Severity.review, "Supplier is not in the approved vendor list")
    bank, ifsc = mem.trusted_bank(g) if g else (None, None)
    if inv.bank_account:
        if bank and inv.bank_account != bank:
            add("BANK_CHANGED", Severity.block,
                "Bank account on the invoice differs from the verified account on file. "
                "Payment stays on the verified account; call the vendor on a known number.",
                invoice_account=_mask(inv.bank_account), verified_account=_mask(bank))
        elif bank and inv.ifsc and ifsc and inv.ifsc != ifsc:
            add("IFSC_CHANGED", Severity.block, "IFSC on the invoice differs from the verified IFSC",
                invoice_ifsc=inv.ifsc, verified_ifsc=ifsc)
    if v and not bank:
        add("NO_VERIFIED_BANK", Severity.review, "No human-verified bank account on file for this vendor")
    if v:
        stats = mem.amount_stats(v)
        if stats:
            mean, sd = stats
            z = (inv.grand_total - mean) / sd if sd > 0 else (0 if abs(inv.grand_total - mean) < 1 else 99)
            if z > MANIFEST.limits["anomaly_z"]:
                add("AMOUNT_ANOMALY", Severity.review,
                    f"Amount is {z:.1f} standard deviations above this vendor's usual "
                    f"(mean {mean:,.0f} over {v['invoice_count']} invoices)", z=round(z, 1))
    proposals = []
    if g:
        proposals = tools["vendor_memory.propose"](run_id, g, {
            "name": inv.supplier_name, "bank_account": inv.bank_account, "ifsc": inv.ifsc}, doc_text)
    return {"findings": [f.model_dump() for f in F], "memory_proposals": proposals}


def _mask(acct: str | None) -> str | None:
    return None if not acct else "X" * max(0, len(acct) - 4) + acct[-4:]
