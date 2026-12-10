"""Policy gate: the ONLY component that decides. Pure function, no LLM, fully unit-tested.

Default is not "approve": a run is auto-approved only when every required check ran, nothing
was flagged, the vendor and its bank are verified by a person, and the amount is small.
"""
from __future__ import annotations

from ..models import PolicyResult

REQUIRED_STEPS = ("intake", "guard", "extract", "validate", "match", "risk")
AUTO_APPROVE_LIMIT_INR = 50_000.0


def decide(state: dict) -> PolicyResult:
    findings = all_findings(state)
    reasons, rules = [], []
    missing = [s for s in REQUIRED_STEPS if s not in state.get("done", [])]
    blocks = [f for f in findings if f["severity"] == "block"]
    reviews = [f for f in findings if f["severity"] == "review"]
    if blocks:
        rules.append("P1-integrity-block")
        reasons += [f"{f['code']}: {f['message']}" for f in blocks]
        return PolicyResult(decision="blocked", reasons=reasons, rule_ids=rules)
    if missing:
        rules.append("P2-incomplete-checks")
        reasons.append("checks did not complete: " + ", ".join(missing))
    if reviews:
        rules.append("P3-flagged-for-review")
        reasons += [f"{f['code']}: {f['message']}" for f in reviews]
    inv = (state.get("extract") or {}).get("invoice") or {}
    total = float(inv.get("grand_total") or 0)
    if total > AUTO_APPROVE_LIMIT_INR:
        rules.append("P4-above-auto-limit")
        reasons.append(f"amount {total:,.2f} is above the auto-approve limit {AUTO_APPROVE_LIMIT_INR:,.0f}")
    if state.get("extract", {}).get("degraded") or state.get("guard", {}).get("degraded"):
        rules.append("P5-degraded-mode")
        reasons.append("an AI component was unavailable; decisions in degraded mode always go to a person")
    if rules:
        return PolicyResult(decision="needs_review", reasons=reasons, rule_ids=rules)
    return PolicyResult(decision="auto_approve", rule_ids=["P0-all-clear"],
                        reasons=["all checks passed; verified vendor and bank; within auto-approve limit"])


def all_findings(state: dict) -> list[dict]:
    out = []
    for step in REQUIRED_STEPS:
        out += (state.get(step) or {}).get("findings", [])
    return out
