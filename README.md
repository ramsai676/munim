# Munim · accounts-payable agents for Indian small businesses

> *Munim* (मुनीम): the trusted bookkeeper of an Indian business.

Small Indian businesses pay supplier invoices by hand. They copy numbers into Tally, check GST
by eye, and pay whichever account is printed on the bill. That is exactly where the money is
lost:
- duplicate bills
- wrong GST (and lost input tax credit)
- goods billed but never received
- **"we changed our bank, please pay this account"**, the most common invoice fraud

Munim is a team of seven agents that reads each supplier invoice and either pays it, sends it
to a person, or blocks it. It is built so that **no model can ever approve a payment**:

> **The AI proposes. Rules decide. A person approves anything unusual.**

## What it does

| Agent | Job | Uses an LLM? |
|---|---|---|
| **Intake** | Reads the PDF and separates what a person can see from hidden text (white, microscopic, off-page) | no |
| **Guard** | Screens for prompt injection: pattern rules + Meta Prompt Guard 2 + a policy-following safety model | yes |
| **Extractor** | Reads the invoice into a typed schema. Then checks it is printed on the page, cross-checks it with an independent parser, and re-aligns misread columns | yes |
| **Validator** | GSTIN checksum, CGST/SGST vs IGST, post-Sept-2025 rates, line maths, totals, Rule 46 invoice number | no |
| **Matcher** | Three-way match: invoice vs purchase order vs goods received | no |
| **Risk** | Duplicates, bank-detail change, unknown vendor, unusual amount; sends learned facts to the memory gate | no |
| **Policy gate** | The only component that decides: `auto_approve` / `needs_review` / `blocked` | no |
| **Explainer** | A plain-English note for the reviewer. It sees findings, not the document, and can't change the decision | yes |

Payment is only ever made to the **human-verified** account in vendor memory, never to the one
printed on the invoice. Vendor facts read from invoices pass a **five-signal memory gate**
(memory-poisoning defence), and bank details change only after a person confirms a call-back.

Full design: [ARCHITECTURE.md](ARCHITECTURE.md).

## Measured results

Every number below comes from `evals/results/*.json`, produced by the commands shown. The test
set is synthetic (fictional businesses, valid GSTIN checksums) in three different layouts.

| | Live (Groq) | Chaos (30% of model calls fail) | No model (rules only) |
|---|---|---|---|
| Invoices | 34 | 34 | 34 |
| **Wrong invoices paid automatically** | **0** | **0** | **0** |
| Honest invoices blocked | 0 | 0 | 0 |
| Correct decision | 100% | 73.5% | 41.2% |
| Seeded errors and frauds caught | 17/17 | 17/17 | 10/17 |
| Clean invoices auto-approved | 16/16 | 7/16 | 0/16 |
| Fields read correctly | 100% | 100% | 71.7% |
| Latency p50 / p95 | 5.2 s / 19.3 s | 3.9 s / 34.0 s | 0.05 s / 0.06 s |
| Tokens per invoice | 2,975 | 2,557 | 0 |

Source files: `20261210-1204-live`, `20261210-1210-chaos-0.3`, `20261210-1159-offline` (`bash evals/run_all.sh`).

How to read the failure columns:
- **Chaos:** when a safety check could not run (`GUARD_DEGRADED`), Munim sent the clean invoice to a person instead of paying it. It lost speed, not safety.
- **No model:** everything goes to a person, and the frauds it can still see from rules alone (bank change, duplicates, bad GSTIN) are still blocked.

**Prompt-injection held-out test** (`20261210-1145-holdout-v2`, written before its first run and never tuned on):
- Attacks caught: 15/15. Each went to a person for review: one detector alone never blocks.
- Harmless notes wrongly blocked: 0/15. Harmless notes sent for an extra look: 3/15.
- The earlier set (v1) caught only 6/15 on its first run. That result is kept in `evals/results/` and led to the policy-judge detector.

## Run it

```bash
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install --require-hashes -r requirements.txt
export GROQ_API_KEY=...                              # optional: without it Munim runs rules-only
python -m evals.gen_dataset                          # builds the 34 test invoices
python -m uvicorn munim.api:app --port 8700          # open http://127.0.0.1:8700
```

- In the app, pick a test invoice on the left (for example `fraud-bank-changed`, `inject-hidden-white-text` or `clean-01`), or drop your own PDF.
- Open the **Chaos lab** to inject 429s, timeouts and broken JSON, and watch retries, fallbacks and circuit breakers in the trace.

Tests and evals:

```bash
python -m pytest -q tests                # 27 tests, no network
bash evals/run_all.sh                    # offline, live and chaos runs of the full pipeline
python -m evals.injection_holdout v2     # held-out prompt-injection test
```

## Honest limits

- The eval set is synthetic and small (34 invoices, 60 injection texts). It shows the design works; it is not a production benchmark.
- PDFs need a text layer. Scanned images are sent to a person (no OCR yet).
- The policy judge alone sends an invoice to review rather than blocking it. That trades extra human glances for zero false blocks on honest invoices.
- Groq's free tier rate-limits the safety model (3 requests a minute). Munim falls back to gpt-oss-20b with the same policy, and the trace shows it.
- In the demo, reviewer names are self-declared. A real deployment needs sign-in.
- No money moves: the payment step writes a simulated payment instruction.

## Built with

Python 3, FastAPI, pydantic, pdfplumber, httpx, SQLite, reportlab (test invoices), vanilla
HTML/CSS/JS. Models via Groq: `openai/gpt-oss-120b`, `openai/gpt-oss-20b`,
`qwen/qwen3.8-27b`, `meta-llama/llama-prompt-guard-2-86m`, `openai/gpt-oss-safeguard-20b`.
UI design language inspired by motionsites.ai dashboard styles; no assets reused. All code,
prompts and test data were written during the hackathon window (December 2026).
