"""Agent manifests and least-privilege tool access.

Each agent declares what it reads, which tools it may call, its limits, and whether its
output needs a person. The orchestrator hands an agent a ToolBox that refuses anything not
in the manifest, so a confused or manipulated agent cannot reach a tool it was not given.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..llm import Budget, LLMGateway
from ..memory import VendorMemory
from ..store import Store


@dataclass(frozen=True)
class Manifest:
    name: str
    purpose: str
    reads: tuple[str, ...]
    tools: tuple[str, ...]
    writes: tuple[str, ...] = ()
    uses_llm: bool = False
    sees_untrusted_text: bool = False
    needs_human: bool = False
    limits: dict = field(default_factory=dict)


class ToolDenied(PermissionError):
    pass


class ToolBox:
    """Capability object: exposes only the tools named in the manifest."""

    def __init__(self, manifest: Manifest, *, store: Store, memory: VendorMemory,
                 llm: LLMGateway, budget: Budget):
        self._m = manifest
        self._impl: dict[str, Any] = {
            "llm": llm,
            "prompt_guard": llm.classify_injection,
            "po_db.read": _PoReader(store),
            "ledger.read": _LedgerReader(store),
            "vendor_memory.read": memory,
            "vendor_memory.propose": memory.propose,
        }
        self.budget = budget

    def __getitem__(self, name: str) -> Any:
        if name not in self._m.tools:
            raise ToolDenied(f"agent '{self._m.name}' is not allowed to use '{name}'")
        return self._impl[name]


class _PoReader:
    def __init__(self, s: Store):
        self.s = s

    def po(self, po_number: str) -> dict | None:
        r = self.s.q("SELECT * FROM pos WHERE po_number=?", (po_number,))
        return r[0] if r else None

    def grns(self, po_number: str) -> list[dict]:
        return self.s.q("SELECT * FROM grns WHERE po_number=?", (po_number,))


class _LedgerReader:
    def __init__(self, s: Store):
        self.s = s

    def same_invoice(self, gstin: str, invoice_no: str, exclude_run: str) -> list[dict]:
        return self.s.q("SELECT * FROM ledger WHERE supplier_gstin=? AND UPPER(REPLACE(invoice_no,' ',''))=? "
                        "AND run_id<>? AND status<>'rejected'",
                        (gstin, invoice_no.upper().replace(" ", ""), exclude_run))

    def near_duplicates(self, gstin: str, total: float, inv_date: str | None, exclude_run: str) -> list[dict]:
        return self.s.q("SELECT * FROM ledger WHERE supplier_gstin=? AND ABS(grand_total-?)<1 "
                        "AND run_id<>? AND status<>'rejected' "
                        "AND (? IS NULL OR invoice_date IS NULL OR ABS(julianday(invoice_date)-julianday(?))<=7)",
                        (gstin, total, exclude_run, inv_date, inv_date))
