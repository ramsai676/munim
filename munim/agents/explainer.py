"""Explainer agent: writes a short note for the human reviewer.

It receives only the decision and the structured findings, never the raw document, so text
planted in an invoice cannot reach it. Its output is display-only: the decision was fixed by
the policy gate before this agent runs, and nothing reads its text back into the pipeline.
"""
from __future__ import annotations

import json

from ..llm import LLMUnavailable
from .base import Manifest, ToolBox

MANIFEST = Manifest(
    name="explainer",
    purpose="Plain-language note for the reviewer (display only, cannot change the decision)",
    reads=("decision", "structured findings (no document text)"),
    tools=("llm",),
    uses_llm=True,
    limits={"max_output_tokens": 400},
)

SYSTEM = (
    "You are an accounts-payable assistant for an Indian small business. In at most 4 short "
    "bullet points, tell the reviewer what is wrong and the exact next action (for example: call "
    "the vendor on the number already on file). The decision is final and already made; do not "
    "argue with it or suggest approving a blocked invoice. Plain English, no jargon, no emojis."
)


def fallback(decision: str, findings: list[dict]) -> str:
    if not findings:
        return f"- Decision: {decision}. All checks passed."
    return "\n".join(f"- {f['message']}" for f in findings[:5])


async def run(decision: str, findings: list[dict], invoice: dict | None, tools: ToolBox) -> dict:
    facts = {"decision": decision,
             "invoice": {k: (invoice or {}).get(k) for k in ("invoice_no", "supplier_name", "grand_total")},
             "findings": [{"code": f["code"], "severity": f["severity"], "message": f["message"]} for f in findings]}
    try:
        res = await tools["llm"].complete(
            [{"role": "system", "content": SYSTEM}, {"role": "user", "content": json.dumps(facts)}],
            tools.budget, max_tokens=MANIFEST.limits["max_output_tokens"], temperature=0.2)
        return {"text": res.content.strip(), "model": res.model, "tokens": res.tokens, "attempts": res.attempts}
    except LLMUnavailable as e:
        return {"text": fallback(decision, findings), "model": None, "tokens": 0,
                "attempts": getattr(e, "attempts", []), "degraded": True}
