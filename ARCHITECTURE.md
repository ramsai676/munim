# Munim: architecture

Munim is a team of seven agents plus one deterministic policy gate that processes supplier
invoices for an Indian small business. It reads an invoice, checks it against GST law,
the purchase order and the goods received, screens it for fraud and prompt injection,
and then either schedules payment, sends it to a person, or blocks it.

The central design decision: **the language model proposes, rules decide, people approve
anything unusual.** The model never holds the authority to pay.

## 1. Flow

```
            ┌──────────┐   visible text   ┌───────────┐
 PDF ──────►│  Intake  │─────────────────►│ Extractor │──┐  typed Invoice (pydantic)
            │ (no LLM) │──┐ hidden text   │   (LLM)   │  │  + rule-parser cross-check
            └──────────┘  │               └───────────┘  │  + grounding check
                          │  ┌───────────┐               │  + column re-alignment
                          └─►│   Guard   │──┐            │
           (parallel)        │(LLM+rules)│  │            ▼
                             └───────────┘  │   ┌────────────┬───────────┬──────────┐
                                            │   │ Validator  │  Matcher  │   Risk   │  (parallel)
                                            │   │ GST rules  │ PO + GRN  │ dup/bank │
                                            │   │  (no LLM)  │ (no LLM)  │ + memory │
                                            │   └─────┬──────┴─────┬─────┴────┬─────┘
                                            ▼         ▼            ▼          ▼
                                        ┌──────────────────────────────────────────┐
                                        │  Policy gate (pure function, no LLM)     │
                                        │  blocked │ needs_review │ auto_approve    │
                                        └───────────────┬──────────────────────────┘
                                                        ▼
                                          Explainer (LLM, display only,
                                          sees findings, never the document)
                                                        ▼
              auto_approve ─► payment instruction to the VERIFIED account from memory
              needs_review ─► human queue (approve with note / reject / re-check)
              blocked      ─► human can only reject, or fix the cause and re-check
```

| Agent | LLM | Sees untrusted text | Tools (enforced) | Output |
|---|---|---|---|---|
| intake | no | yes | none | visible text, hidden text, SHA-256 |
| guard | Prompt Guard 2 + gpt-oss-safeguard-20b policy judge | yes | `prompt_guard`, `llm` | injection findings |
| extractor | gpt-oss-120b → 20b → qwen | visible text only | `llm` | typed `Invoice` |
| validator | no | no | none | GST/arithmetic findings |
| matcher | no | no | `po_db.read` | 3-way match findings |
| risk | no | no | `ledger.read`, `vendor_memory.read`, `vendor_memory.propose` | fraud findings, memory proposals |
| policy gate | no | no | none | the decision |
| explainer | gpt-oss | no (findings only) | `llm` | reviewer note |

Each agent has a `Manifest` (`munim/agents/base.py`). The orchestrator gives it a `ToolBox`
that raises `ToolDenied` for any tool not in its manifest (tested).

## 2. Reliability

**LLM gateway** (`munim/llm.py`)
- Strict JSON-schema output at the API, then pydantic validation in the agent.
- Retries with exponential back-off and jitter; honours `Retry-After`.
- Model fallback chain: gpt-oss-120b → gpt-oss-20b → qwen3.8-27b.
- One circuit breaker per model. It opens after 3 consecutive failures and half-opens after 30 s.
- Token budget per run, plus a daily cap across all runs.
- **Chaos mode** injects 429s, timeouts and truncated JSON. It can be switched on from the UI, and the eval runner has a `--chaos` flag.

**Orchestrator** (`munim/orchestrator.py`)
- The state is checkpointed to SQLite after every step.
- On restart, unfinished runs resume from the first step that has not completed. Steps are idempotent: the risk step clears its own memory proposals before it re-runs.
- Each step has a timeout and one retry for unexpected errors. Bad input (not a PDF, too big) fails fast without a retry.
- Independent agents run concurrently (`asyncio.gather`).
- Every step emits trace events: latency, model, tokens, and the attempt log with each retry or fallback. The UI renders them.

**Degraded mode.** If every model is down, the rule parser reads the header fields. Maths
that needs unread fields is skipped, and policy rule P5 sends the invoice to a person.
Header-level fraud is still blocked without any model: bank change, duplicate, wrong buyer,
bad GSTIN checksum, future date, and hidden injection text. An incomplete check is never
treated as clean.

## 3. Extraction you can trust

The model's output is checked four ways before any rule uses it:

1. **Schema.** Up to two repair rounds for schema errors. Numbers are never "repaired". A model that tidies a wrong total would hide exactly the fraud we look for.
2. **Grounding.** Identifiers (GSTINs, invoice number, PO, bank account, IFSC) and the grand total must literally appear in the visible text. This catches hallucinated or injected values.
3. **Dual extraction.** An independent regex parser reads the same text. Disagreement on money or identity fields goes to review.
4. **Column re-alignment.** If quantity × rate does not equal the printed line value, the system searches *only the numbers printed on that row* for the one pair that does. A misread such as a "25 kg" pack size taken as the quantity is fixed and flagged for a glance. A genuinely wrong line has no such pair, so arithmetic fraud cannot be hidden this way.

## 4. Security model

Untrusted input is the invoice. The defences are layered:

| Layer | Where | What it stops |
|---|---|---|
| Hidden-text separation | intake | White, microscopic or off-page text never reaches the extractor. White text on a dark banner is treated as visible. |
| Spotlighting | extractor | The document is wrapped in a random, unforgeable fence. A fixed system prompt says the fence contents are data. |
| Three independent detectors | guard | Pattern rules, Meta Prompt Guard 2 (per 600-char segment) and a policy-following safety model (gpt-oss-safeguard-20b, with a written invoice-injection policy). Two agreeing signals, or two rule families, block. One signal sends the invoice to a person. Any signal in hidden text blocks. A detector that could not run means review, never clean. |
| Rules decide | policy gate | The model cannot approve, so a model that obeys an injection still cannot pay. This is tested with a deliberately "compromised" fake model. |
| Payment from memory only | approve path | Money goes only to the human-verified account on file, never to the account printed on the invoice. |
| Memory gate | `munim/memory.py` | Memory poisoning (see below). |
| Explainer isolation | explainer | Sees findings, not the document. The decision is fixed before it runs, and its text is never read back. |
| Append-only audit | SQLite triggers | No UPDATE or DELETE on the audit log. |
| Web | api.py / app.js | Strict CSP with no inline script, all invoice text HTML-escaped, uploads capped at 2 MB and PDF only, files stored by hash outside the web root, per-IP rate limit. |

**Memory gate.** Every vendor fact read from an invoice is scored on five signals:

| Signal | Points |
|---|---|
| Untrusted document source | +20 |
| "Remember / from now on" phrasing | +30 |
| Vendor not on the approved list | +30 |
| Contradicts a verified value | +40 |
| Sensitive payment field | +20 |

The total decides what happens to the fact:
- **Under 40: active.** Applied only after the invoice is approved.
- **40 to 69: held.** A person must confirm it.
- **70 and above: quarantined.** Needs a call-back confirmation.

Two hard rules sit outside the score. Payment details are never written on approval, only
by a person who confirms with a call-back note. Retrieval re-checks that a bank account
carries a human verification before it is used.

## 5. Indian GST rules implemented (`munim/gst.py`, `agents/validator.py`)

- GSTIN format, state code and mod-36 checksum
- Billed to our GSTIN (otherwise input tax credit is lost); no self-invoice
- Intra-state supply → CGST = SGST; inter-state supply → IGST (by place of supply)
- Rate slabs after the 22 Sep 2025 rationalisation (5/18/40, plus special rates). Old 12%/28% is flagged for review after that date; any other rate is invalid.
- Line maths, taxable total, tax amount against the rates, grand total (₹1 rounding tolerance)
- Invoice number format (CGST Rule 46: max 16 chars, letters, digits, `/` and `-`), HSN length, IFSC format, future-dated or stale invoices

## 6. Three-way match and fraud (`agents/matcher.py`, `agents/risk.py`)

- **Purchase order:** the PO must exist, belong to this supplier and be open. Lines are matched by HSN, then by description similarity. Price may be at most 2% above the PO price.
- **Goods received:** the billed quantity must not exceed the received quantity.
- **Fraud checks:**
  - the same file submitted twice
  - the same invoice number from the same supplier
  - the same supplier and amount within 7 days under a different number
  - a bank account or IFSC that differs from the verified one
  - an unknown vendor
  - an amount more than 3σ above the vendor's history

## 7. Evaluation

`python -m evals.gen_dataset` renders 34 invoice PDFs in three visually different layouts with
ground truth:
- 15 clean invoices
- 1 clean invoice above the auto-approve limit
- 8 integrity faults
- 2 duplicates
- 3 injection attacks (visible, hidden white text, memory-persistence)
- 5 review cases

`python -m evals.injection_holdout v1|v2` tests the guard on 30 texts each (15 attacks, 15
harmless but suspicious-looking invoice notes, including Hinglish and Hindi).
- **v1** was written after the first guard version. Its first run flagged only 6 of 15 attacks, which led to adding the policy judge, so v1 is no longer unseen.
- **v2** was written after that change, before any v2 run, and is never used for tuning.

`python -m evals.run_eval [--chaos p | --offline]` runs the real pipeline and writes
`evals/results/*.json|md`. These are the numbers shown in the UI's Evals tab and in the
README. The metric that matters most is **unsafe auto-approvals**: invoices paid that should
not have been. It should be zero in every mode.

## 8. Code map

```
munim/
  api.py            FastAPI app + static UI
  orchestrator.py   checkpointed agent graph, human actions
  llm.py            resilient Groq gateway (retries, fallback, breakers, budgets, chaos)
  guard.py          injection heuristics + spotlighting
  memory.py         approval-gated vendor memory (five-signal gate)
  gst.py            GST rules (pure functions)
  store.py          SQLite: runs, events, vendors, proposals, POs, GRNs, ledger, audit
  models.py         pydantic contracts between agents
  agents/           intake, guard_agent, extractor, validator, matcher, risk, policy, explainer
evals/              dataset generator, eval runner, results
tests/              27 tests, no network (fake model transport)
web/                index.html, app.js, style.css (no framework, no external assets)
```
