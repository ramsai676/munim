"""Extractor agent: LLM structured extraction, checked three ways.

1. Strict JSON schema at the API, then pydantic validation. Schema errors get up to two
   repair rounds (the error text is fed back). Arithmetic is NEVER repaired: a model that
   "fixes" a wrong total would hide exactly the fraud we are looking for.
2. Grounding: identifiers and payment details the model returns must literally appear in
   the visible text. Anything not found is flagged as possibly hallucinated.
3. Dual extraction: an independent rule-based parser reads the same text; disagreement on
   money or identity fields goes to review.
If every model is down, the rule parser alone is used and the run is marked degraded.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime

from pydantic import ValidationError

from ..guard import spotlight, system_rules
import asyncio
import os

from ..llm import BudgetExceeded, LLMUnavailable
from ..models import Finding, Invoice, Severity
from .base import Manifest, ToolBox

MANIFEST = Manifest(
    name="extractor",
    purpose="Turn invoice text into a typed Invoice; cross-check with a rule parser",
    reads=("visible text only (hidden text is withheld)",),
    tools=("llm",),
    uses_llm=True,
    sees_untrusted_text=True,
    limits={"repair_rounds": 2, "max_output_tokens": 2500},
)

_S = {"type": "string"}
_SN = {"type": ["string", "null"]}
_N = {"type": "number"}
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "invoice_no": _S, "invoice_date": {**_SN, "description": "YYYY-MM-DD"},
        "supplier_name": _S, "supplier_gstin": _SN, "buyer_gstin": _SN,
        "place_of_supply": {**_SN, "description": "2-digit state code"}, "po_number": _SN,
        "lines": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"description": _S, "hsn": _SN, "quantity": _N, "unit_price": _N,
                           "taxable_value": _N, "gst_rate": _N},
            "required": ["description", "hsn", "quantity", "unit_price", "taxable_value", "gst_rate"]}},
        "taxable_total": _N, "cgst": _N, "sgst": _N, "igst": _N, "grand_total": _N,
        "bank_account": _SN, "ifsc": _SN,
    },
}
SCHEMA["required"] = list(SCHEMA["properties"])

INSTRUCTIONS = (
    "Extract the GST tax invoice into the JSON schema. Copy numbers exactly as printed "
    "(no recalculation, no correction, even if they look wrong). Amounts in rupees as numbers "
    "without commas. gst_rate is the percentage for the line (CGST+SGST combined, or IGST). "
    "Use 0 for a tax that is not printed. Dates as YYYY-MM-DD. Read line items by the table's "
    "column headers: numbers that are part of an item name (pack sizes like '25 kg', '5 L') "
    "belong to the description, not to quantity or rate."
)

PATIENT_RETRY_S = float(os.environ.get("MUNIM_PATIENT_RETRY_S", "31"))

GSTIN_ANY = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z]\b")
_MONEY = r"(?:Rs\.?|INR|₹)?\s*([0-9][0-9,]*\.?[0-9]*)"


def _num(s: str | None) -> float | None:
    try:
        return float(s.replace(",", "")) if s else None
    except ValueError:
        return None


def _date(s: str | None) -> str | None:
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d %b %Y", "%d-%b-%Y", "%d %B %Y", "%d-%B-%Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date().isoformat()
        except ValueError:
            pass
    return None


def rule_parse(text: str) -> dict:
    """Independent, deterministic parser. Deliberately simple; used for cross-checks."""
    t = text
    out: dict = {}
    gst = GSTIN_ANY.findall(t)
    m = re.search(r"(?:Supplier|Seller|From|Sold\s*by)[^\n]*?\n?.*?GSTIN\s*[:\-]?\s*(" + GSTIN_ANY.pattern[2:-2] + ")", t, re.I | re.S)
    out["supplier_gstin"] = m.group(1) if m else (gst[0] if gst else None)
    m = re.search(r"(?:Buyer|Bill(?:ed)?\s*To|Recipient|Customer)[\s\S]{0,200}?GSTIN\s*[:\-]?\s*(" + GSTIN_ANY.pattern[2:-2] + ")", t, re.I)
    out["buyer_gstin"] = m.group(1) if m else (gst[1] if len(gst) > 1 else None)
    m = re.search(r"Invoice\s*(?:No|Number|#)\.?\s*[:\-]?\s*([A-Za-z0-9/\-]{1,20})", t, re.I)
    out["invoice_no"] = m.group(1) if m else None
    m = re.search(r"(?:Invoice\s*)?Dated?\s*[:\-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}|\d{1,2}[ -][A-Za-z]{3,9}[ -]\d{4})", t, re.I)
    out["invoice_date"] = _date(m.group(1)) if m else None
    totals = re.findall(r"(?:Grand\s*Total|Total\s*Invoice\s*Value|Amount\s*Payable|Net\s*Payable|Invoice\s*Total)\s*(?:\(.*?\))?\s*[:\-]?\s*" + _MONEY, t, re.I)
    out["grand_total"] = _num(totals[-1]) if totals else None
    m = re.search(r"(?:P\.?O\.?|Purchase\s*Order)\s*(?:No|Number|#|Ref)?\.?\s*[:\-]?\s*([A-Z0-9][A-Z0-9/\-]{2,20})", t, re.I)
    out["po_number"] = m.group(1) if m else None
    m = re.search(r"(?:A/?c|Account)\s*(?:No|Number)?\.?\s*[:\-]?\s*(\d[\d ]{7,20}\d)", t, re.I)
    out["bank_account"] = re.sub(r"\D", "", m.group(1)) if m else None
    m = re.search(r"\b([A-Z]{4}0[A-Z0-9]{6})\b", t)
    out["ifsc"] = m.group(1) if m else None
    return out


_NUM = re.compile(r"(?<![A-Za-z0-9])[0-9][0-9,]*(?:\.[0-9]+)?")


def realign_lines(inv: Invoice, text: str) -> list[dict]:
    """Deterministic rescue for column misreads (e.g. a pack size taken as the quantity).

    For a line whose quantity x rate does not equal its printed value, look at the printed
    row and search ONLY the numbers printed on it for a quantity and rate whose product is
    the printed value. Exactly one such pair -> use it (reported as a finding). Zero or
    several -> leave the line untouched and let the validator flag it. A genuinely wrong
    line has no such pair, so this can never hide an arithmetic fault.
    """
    fixes = []
    rows = text.splitlines()
    for i, ln in enumerate(inv.lines, 1):
        if abs(ln.quantity * ln.unit_price - ln.taxable_value) <= 1.0:
            continue
        val_strs = {f"{ln.taxable_value:.2f}", f"{ln.taxable_value:,.2f}", _indian(ln.taxable_value)}
        row = next((r for r in rows if any(v in r for v in val_strs)), None)
        if not row:
            continue
        nums = [float(n.replace(",", "")) for n in _NUM.findall(row)]
        nums = [n for n in nums if abs(n - ln.taxable_value) > 0.005]
        pairs = {(q, p) for a, q in enumerate(nums) for b, p in enumerate(nums)
                 if a < b and q > 0 and p > 0 and abs(q * p - ln.taxable_value) <= 1.0}
        if len(pairs) == 1:
            q, p = pairs.pop()
            fixes.append({"line": i, "from": {"quantity": ln.quantity, "unit_price": ln.unit_price},
                          "to": {"quantity": q, "unit_price": p}})
            ln.quantity, ln.unit_price = q, p
    return fixes


def _norm(s: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", s.upper())


def _grounded(value: str | None, text_norm: str) -> bool:
    return value is None or _norm(value) in text_norm


def _money_in_text(v: float, text: str) -> bool:
    cands = {f"{v:,.2f}", f"{v:.2f}", f"{v:,.0f}", f"{v:.0f}", _indian(v)}
    return any(c in text for c in cands)


def _indian(v: float) -> str:
    whole, frac = f"{v:.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = ",".join([head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1])
        whole = head + "," + tail
    return f"{whole}.{frac}"


async def run(intake: dict, tools: ToolBox) -> dict:
    text = intake["text"]
    rules = rule_parse(text)
    fenced, fence = spotlight(text)
    msgs = [{"role": "system", "content": system_rules(fence) + "\n\n" + INSTRUCTIONS},
            {"role": "user", "content": fenced}]
    findings: list[Finding] = []
    attempts: list[dict] = []
    inv: Invoice | None = None
    model, tokens, degraded = None, 0, False
    try:
        for round_no in range(MANIFEST.limits["repair_rounds"] + 1):
            res = await tools["llm"].complete(msgs, tools.budget, schema=SCHEMA,
                                              max_tokens=MANIFEST.limits["max_output_tokens"])
            attempts += res.attempts
            model, tokens = res.model, tokens + res.tokens
            try:
                inv = Invoice.model_validate(json.loads(res.content))
                break
            except (ValidationError, ValueError) as e:
                attempts.append({"repair_round": round_no + 1, "error": str(e)[:300]})
                msgs += [{"role": "assistant", "content": res.content},
                         {"role": "user", "content": f"That JSON failed validation: {str(e)[:600]}. "
                                                     "Return corrected JSON only. Do not change any printed number."}]
    except LLMUnavailable as e:
        attempts += getattr(e, "attempts", [])
        # patient retry: rate limits are usually short; wait out the breaker cool-down once
        if not isinstance(e, BudgetExceeded) and PATIENT_RETRY_S > 0 and tools["llm"].configured:
            await asyncio.sleep(PATIENT_RETRY_S)
            try:
                res = await tools["llm"].complete(msgs, tools.budget, schema=SCHEMA,
                                                  max_tokens=MANIFEST.limits["max_output_tokens"])
                attempts += res.attempts + [{"patient_retry": "ok"}]
                model, tokens = res.model, tokens + res.tokens
                inv = Invoice.model_validate(json.loads(res.content))
            except (LLMUnavailable, ValidationError, ValueError) as e2:
                attempts += getattr(e2, "attempts", []) + [{"patient_retry": "failed"}]
    if inv is None:
        degraded = True
        findings.append(Finding(agent="extractor", code="EXTRACTION_DEGRADED", severity=Severity.review,
                                message="AI extraction unavailable; fell back to the rule parser. "
                                        "A person must check every field.", evidence={"attempts": attempts[-6:]}))
        try:
            inv = Invoice(invoice_no=rules.get("invoice_no") or "UNKNOWN",
                          invoice_date=rules.get("invoice_date"), supplier_name="(unread)",
                          supplier_gstin=rules.get("supplier_gstin"), buyer_gstin=rules.get("buyer_gstin"),
                          po_number=rules.get("po_number"), taxable_total=0,
                          grand_total=rules.get("grand_total") or 0,
                          bank_account=rules.get("bank_account"), ifsc=rules.get("ifsc"))
        except ValidationError:
            return {"invoice": None, "rules": rules, "degraded": True, "model": None, "tokens": tokens,
                    "attempts": attempts, "findings": [f.model_dump() for f in findings]}
    else:
        fixes = realign_lines(inv, text)
        if fixes:
            findings.append(Finding(agent="extractor", code="LINE_REALIGNED", severity=Severity.review,
                                    message=f"{len(fixes)} line(s) were misread by the model and re-aligned from "
                                            "the printed row (quantity x rate = printed value). Please glance at them.",
                                    evidence={"fixes": fixes}))
        tn = _norm(text)
        ungrounded = [f for f in ("invoice_no", "supplier_gstin", "buyer_gstin", "bank_account", "ifsc", "po_number")
                      if not _grounded(getattr(inv, f), tn)]
        if not _money_in_text(inv.grand_total, text):
            ungrounded.append("grand_total")
        if ungrounded:
            findings.append(Finding(agent="extractor", code="UNGROUNDED_VALUE", severity=Severity.review,
                                    message="Values returned by the model are not printed on the invoice: "
                                            + ", ".join(ungrounded), evidence={"fields": ungrounded}))
        diffs = {}
        for f in ("supplier_gstin", "buyer_gstin", "invoice_no", "grand_total", "bank_account", "ifsc"):
            a, b = getattr(inv, f), rules.get(f)
            if a is None or b is None:
                continue
            same = abs(float(a) - float(b)) < 1 if f == "grand_total" else _norm(str(a)) == _norm(str(b))
            if not same:
                diffs[f] = {"llm": a, "rules": b}
        if diffs:
            findings.append(Finding(agent="extractor", code="EXTRACTION_DISAGREEMENT", severity=Severity.review,
                                    message="AI and rule parser read different values: " + ", ".join(diffs),
                                    evidence=diffs))
    return {"invoice": json.loads(inv.model_dump_json()), "rules": rules, "degraded": degraded,
            "model": model, "tokens": tokens, "attempts": attempts,
            "findings": [f.model_dump() for f in findings]}


def today() -> date:
    return date.today()
