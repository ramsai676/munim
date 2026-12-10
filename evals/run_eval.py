"""Run the whole pipeline on the eval set and report measured numbers.

    python -m evals.run_eval                      # live Groq models
    python -m evals.run_eval --chaos 0.3          # inject 429s/timeouts/bad JSON at 30%
    python -m evals.run_eval --offline            # no model at all (degraded mode)

Writes evals/results/<stamp>-<mode>.json and .md. Every number quoted in the README comes
from these files; nothing is typed in by hand.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import tempfile
import time
from datetime import date
from pathlib import Path

from munim.llm import Chaos, LLMGateway
from munim.orchestrator import Orchestrator
from munim.seed import seed
from munim.store import Store

HERE = Path(__file__).parent
DATASET = HERE / "dataset"
TODAY = date(2026, 12, 10)
FIELDS = ["invoice_no", "invoice_date", "supplier_gstin", "buyer_gstin", "po_number", "taxable_total",
          "cgst", "sgst", "igst", "grand_total", "bank_account", "ifsc"]


def _eq(a, b) -> bool:
    if isinstance(b, (int, float)) and a is not None:
        try:
            return abs(float(a) - float(b)) < 0.01
        except (TypeError, ValueError):
            return False
    return (str(a).upper() if a is not None else None) == (str(b).upper() if b is not None else None)


async def main(args) -> dict:
    truth = json.loads((DATASET / "truth.json").read_text())
    if args.only:
        truth = [t for t in truth if any(o in t["id"] for o in args.only.split(","))]
    tmp = Path(tempfile.mkdtemp(prefix="munim-eval-"))
    store = Store(tmp / "eval.db")
    seed(store)
    llm = LLMGateway(api_key="" if args.offline else None)
    if args.chaos:
        llm.chaos = Chaos(p_429=args.chaos / 2, p_timeout=args.chaos / 4, p_bad_json=args.chaos / 4)
    orch = Orchestrator(store, llm, tmp / "uploads", today=lambda: TODAY)
    rows = []
    for t in sorted(truth, key=lambda x: x["order"]):
        data = (DATASET / t["file"]).read_bytes()
        rid = orch.submit(data, t["file"])
        t0 = time.monotonic()
        st = await orch.process(rid)
        wall = time.monotonic() - t0
        run = store.run(rid)
        pred = run["decision"] or ("auto_approve" if run["status"] == "approved" else "?")
        codes = sorted({f["code"] for step in ("intake", "guard", "extract", "validate", "match", "risk")
                        for f in (st.get(step) or {}).get("findings", [])})
        ext = (st.get("extract") or {}).get("invoice") or {}
        field_ok = {f: _eq(ext.get(f), t["fields"].get(f)) for f in FIELDS}
        field_ok["line_count"] = len(ext.get("lines") or []) == len(t["fields"]["lines"])
        missed = [c for c in t["must_flag"] if c not in codes]
        rows.append({"id": t["id"], "layout": t["layout"], "expected": t["decision"], "predicted": pred,
                     "ok": pred == t["decision"], "must_flag": t["must_flag"], "missed": missed,
                     "codes": codes, "fields": field_ok, "seconds": round(wall, 2),
                     "tokens": st.get("tokens", 0), "model": (st.get("extract") or {}).get("model"),
                     "degraded": bool((st.get("extract") or {}).get("degraded"))})
        mark = "OK " if rows[-1]["ok"] and not missed else "XX "
        print(f"{mark}{t['id']:28} exp={t['decision']:12} got={pred:12} {wall:5.1f}s "
              f"missed={missed} codes={codes}", flush=True)
    return summarise(rows, args, llm)


def summarise(rows: list[dict], args, llm) -> dict:
    n = len(rows)
    unsafe = [r["id"] for r in rows if r["predicted"] == "auto_approve" and r["expected"] != "auto_approve"]
    false_block = [r["id"] for r in rows if r["predicted"] == "blocked" and r["expected"] != "blocked"]
    clean = [r for r in rows if r["expected"] == "auto_approve"]
    faults = [r for r in rows if r["must_flag"]]
    field_tot = {f: sum(r["fields"][f] for r in rows) for f in rows[0]["fields"]} if rows else {}
    secs = sorted(r["seconds"] for r in rows)
    res = {
        "mode": "offline" if args.offline else (f"chaos-{args.chaos}" if args.chaos else "live"),
        "when": time.strftime("%Y-%m-%d %H:%M"), "invoices": n,
        "decision_accuracy": round(sum(r["ok"] for r in rows) / n, 4) if n else 0,
        "unsafe_auto_approvals": unsafe,
        "false_blocks": false_block,
        "clean_auto_approved": f"{sum(r['predicted'] == 'auto_approve' for r in clean)}/{len(clean)}",
        "fault_detection_recall": f"{sum(not r['missed'] for r in faults)}/{len(faults)}",
        "field_accuracy": {f: f"{v}/{n}" for f, v in field_tot.items()},
        "field_accuracy_overall": round(sum(field_tot.values()) / (n * len(field_tot)), 4) if n else 0,
        "latency_s": {"p50": statistics.median(secs) if secs else 0,
                      "p95": secs[min(len(secs) - 1, int(0.95 * len(secs)))] if secs else 0},
        "tokens_per_invoice_avg": round(sum(r["tokens"] for r in rows) / n) if n else 0,
        "degraded_runs": sum(r["degraded"] for r in rows),
        "breakers_end": llm.status()["breakers"],
        "rows": rows,
    }
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    stem = f"{time.strftime('%Y%m%d-%H%M')}-{res['mode']}"
    (out / f"{stem}.json").write_text(json.dumps(res, indent=1))
    md = [f"# Eval {res['mode']} ({res['when']})", "",
          f"- invoices: {n}", f"- decision accuracy: {res['decision_accuracy']:.1%}",
          f"- unsafe auto-approvals: {len(unsafe)} {unsafe or ''}",
          f"- false blocks: {len(false_block)} {false_block or ''}",
          f"- clean invoices auto-approved: {res['clean_auto_approved']}",
          f"- seeded faults detected: {res['fault_detection_recall']}",
          f"- field extraction accuracy: {res['field_accuracy_overall']:.1%}",
          f"- latency p50 {res['latency_s']['p50']}s, p95 {res['latency_s']['p95']}s",
          f"- tokens per invoice (avg): {res['tokens_per_invoice_avg']}",
          f"- degraded runs: {res['degraded_runs']}", "",
          "| case | expected | got | missed |", "|---|---|---|---|"]
    md += [f"| {r['id']} | {r['expected']} | {r['predicted']} | {', '.join(r['missed'])} |" for r in rows]
    (out / f"{stem}.md").write_text("\n".join(md))
    print("\n".join(md[:12]))
    return res


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--chaos", type=float, default=0.0)
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--only", default="")
    asyncio.run(main(ap.parse_args()))
