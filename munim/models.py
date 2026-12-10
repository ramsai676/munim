"""Typed contracts passed between agents. Every agent output is validated here."""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class LineItem(BaseModel):
    description: str = Field(max_length=200)
    hsn: str | None = None
    quantity: float
    unit_price: float
    taxable_value: float
    gst_rate: float = Field(ge=0, le=100)


class Invoice(BaseModel):
    """Structured invoice as proposed by the extractor. Untrusted until validated."""
    invoice_no: str = Field(max_length=40)
    invoice_date: date | None = None
    supplier_name: str = Field(max_length=120)
    supplier_gstin: str | None = None
    buyer_gstin: str | None = None
    place_of_supply: str | None = Field(default=None, description="2-digit state code")
    po_number: str | None = None
    lines: list[LineItem] = Field(default_factory=list, max_length=60)
    taxable_total: float
    cgst: float = 0.0
    sgst: float = 0.0
    igst: float = 0.0
    grand_total: float
    bank_account: str | None = None
    ifsc: str | None = None

    @field_validator("supplier_gstin", "buyer_gstin", "ifsc")
    @classmethod
    def _upper(cls, v: str | None) -> str | None:
        return v.strip().upper().replace(" ", "") if v else v

    @field_validator("bank_account")
    @classmethod
    def _digits(cls, v: str | None) -> str | None:
        return "".join(ch for ch in v if ch.isdigit()) or None if v else v

    @field_validator("place_of_supply")
    @classmethod
    def _pos(cls, v: str | None) -> str | None:
        if not v:
            return None
        digits = "".join(ch for ch in v if ch.isdigit())
        return digits[:2].zfill(2) if digits else None


class Severity(str, Enum):
    info = "info"
    review = "review"   # a person must look
    block = "block"     # integrity failure; cannot be paid as-is


class Finding(BaseModel):
    agent: str
    code: str
    severity: Severity
    message: str
    evidence: dict = Field(default_factory=dict)


Decision = Literal["auto_approve", "needs_review", "blocked"]


class PolicyResult(BaseModel):
    decision: Decision
    reasons: list[str]
    rule_ids: list[str]
