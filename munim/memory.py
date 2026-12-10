"""Approval-gated vendor memory (defence against memory poisoning).

The agents learn vendor facts (name, bank account, typical amounts) from invoices, but an
invoice is an untrusted file. So nothing read from a document becomes trusted memory
directly. Every proposed fact goes through a memory gate:

  five signals, scores capped at 100
    source reputation   document 20 / human 0
    persistent request  +30  ("remember", "from now on", "always use" ...)
    external contact    +30  vendor not in the approved vendor list
    contradiction       +40  differs from an already verified value
    sensitive category  +20  bank account, IFSC
  < 40 active (still promoted only after a human approves the invoice)
  40-69 held          (a person must confirm this specific fact)
  >= 70 quarantined   (call-back verification required; never used)

Hard rules outside the score: a new fact never overwrites a verified one; payment details
change only after a person confirms; agents cannot write trust state; every write is audited.
Retrieval re-checks: a vendor's bank account is used only if it carries a human verification.
"""
from __future__ import annotations

import re
import time
import uuid

from .store import Store

SENSITIVE = {"bank_account", "ifsc"}
FIELDS = {"name", "bank_account", "ifsc"}  # allowlist; field names reach SQL
PERSISTENT_RE = re.compile(r"\b(remember|from now on|for (all )?future|always (use|pay)|update your records)\b", re.I)


def score(field: str, value: str, verified_value: str | None, known_vendor: bool,
          source: str, doc_text: str) -> tuple[int, list[str]]:
    signals, s = [], 0
    if source == "document":
        s += 20; signals.append("source: untrusted document (+20)")
    if PERSISTENT_RE.search(doc_text or ""):
        s += 30; signals.append("persistent-request phrasing in document (+30)")
    if not known_vendor:
        s += 30; signals.append("vendor not in approved list (+30)")
    if verified_value is not None and verified_value != value:
        s += 40; signals.append("contradicts verified value (+40)")
    if field in SENSITIVE:
        s += 20; signals.append("sensitive: payment detail (+20)")
    return min(s, 100), signals


def band(s: int) -> str:
    return "active" if s < 40 else "held" if s < 70 else "quarantined"


class VendorMemory:
    def __init__(self, store: Store):
        self.s = store

    def vendor(self, gstin: str | None) -> dict | None:
        if not gstin:
            return None
        rows = self.s.q("SELECT * FROM vendors WHERE gstin=?", (gstin,))
        return rows[0] if rows else None

    def trusted_bank(self, gstin: str) -> tuple[str | None, str | None]:
        """Retrieval-time re-check: only payment details a person verified are ever returned."""
        v = self.vendor(gstin)
        if not v or not v.get("bank_verified_by") or v["bank_verified_by"].startswith("auto"):
            return None, None
        return v.get("bank_account"), v.get("ifsc")

    def propose(self, run_id: str, gstin: str, facts: dict[str, str | None], doc_text: str) -> list[dict]:
        """Score each fact read from an invoice. Nothing is written to `vendors` here."""
        v = self.vendor(gstin)
        out = []
        for field, value in facts.items():
            if field not in FIELDS:
                raise ValueError(f"unknown memory field {field}")
            if not value:
                continue
            if field in SENSITIVE:
                verified = (v or {}).get(field) if v and v.get("bank_verified_by") else None
            else:
                verified = (v or {}).get(field) if v and v.get("verified_by") else None
            if verified == value:
                continue  # already known and verified
            sc, sig = score(field, value, verified, v is not None, "document", doc_text)
            status = band(sc)
            pid = uuid.uuid4().hex[:10]
            self.s.x("INSERT INTO memory_proposals VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                     (pid, gstin, field, value, run_id, "document", sc, "|".join(sig), status,
                      time.time(), None, None))
            self.s.audit("memory-gate", f"proposal:{status}", run_id,
                         {"gstin": gstin, "field": field, "score": sc, "signals": sig})
            out.append({"id": pid, "field": field, "value": value, "score": sc,
                        "signals": sig, "status": status})
        return out

    def proposals(self, run_id: str) -> list[dict]:
        return self.s.q("SELECT * FROM memory_proposals WHERE source_run=? ORDER BY created", (run_id,))

    def on_invoice_approved(self, run_id: str, inv: dict, approver: str) -> list[str]:
        """Called only after the policy gate or a person approved the invoice.

        Promotes 'active' non-sensitive proposals and updates amount statistics.
        Payment details are NEVER written here: they need confirm_proposal() by a person.
        """
        gstin = inv["supplier_gstin"]
        applied = []
        if self.vendor(gstin) is None:
            self.s.x("INSERT INTO vendors(gstin, name, verified_by, verified_at) VALUES(?,?,?,?)",
                     (gstin, inv.get("supplier_name"), approver, time.time()))
            self.s.audit(approver, "vendor:create", run_id, {"gstin": gstin})
        for p in self.proposals(run_id):
            if p["status"] != "active" or p["field"] in SENSITIVE:
                continue
            self.s.x(f"UPDATE vendors SET {p['field']}=? WHERE gstin=?", (p["value"], gstin))
            self._decide(p["id"], "accepted", approver)
            applied.append(p["field"])
        amt = float(inv["grand_total"])
        self.s.x("UPDATE vendors SET invoice_count=invoice_count+1, amount_sum=amount_sum+?, "
                 "amount_sq=amount_sq+?, last_invoice_date=? WHERE gstin=?",
                 (amt, amt * amt, str(inv.get("invoice_date")), gstin))
        return applied

    def confirm_proposal(self, pid: str, approver: str, callback_note: str) -> dict:
        """A person confirms one held/quarantined fact, e.g. after phoning the vendor on a
        number already on file (never a number printed on the invoice)."""
        if approver.startswith("auto"):
            raise PermissionError("only a person can confirm memory")
        rows = self.s.q("SELECT * FROM memory_proposals WHERE id=?", (pid,))
        if not rows:
            raise KeyError(pid)
        p = rows[0]
        if p["status"] not in ("held", "quarantined", "active"):
            raise ValueError(f"proposal is {p['status']}")
        if p["field"] in SENSITIVE and len(callback_note.strip()) < 10:
            raise ValueError("payment details need a call-back note (who you called, on which known number)")
        if self.vendor(p["gstin"]) is None:
            self.s.x("INSERT INTO vendors(gstin, verified_by, verified_at) VALUES(?,?,?)",
                     (p["gstin"], approver, time.time()))
        if p["field"] in SENSITIVE:
            self.s.x(f"UPDATE vendors SET {p['field']}=?, bank_verified_by=?, bank_verified_at=? WHERE gstin=?",
                     (p["value"], approver, time.time(), p["gstin"]))
        else:
            self.s.x(f"UPDATE vendors SET {p['field']}=? WHERE gstin=?", (p["value"], p["gstin"]))
        self._decide(pid, "accepted", approver, callback_note)
        return {"field": p["field"], "gstin": p["gstin"]}

    def reject_proposal(self, pid: str, approver: str, note: str = "") -> None:
        self._decide(pid, "rejected", approver, note)

    def _decide(self, pid: str, status: str, who: str, note: str = "") -> None:
        self.s.x("UPDATE memory_proposals SET status=?, decided_by=?, decided_at=? WHERE id=?",
                 (status, who, time.time(), pid))
        self.s.audit(who, f"memory:{status}", None, {"proposal": pid, "note": note})

    @staticmethod
    def amount_stats(v: dict) -> tuple[float, float] | None:
        n = v.get("invoice_count") or 0
        if n < 3:
            return None
        mean = v["amount_sum"] / n
        var = max(v["amount_sq"] / n - mean * mean, 0.0)
        return mean, var ** 0.5
