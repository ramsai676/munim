"""Orchestrator: a checkpointed, resumable agent graph.

    intake ──► guard ─┐                 ┌► validate ─┐
              extract ┘(parallel) ──────┼► match ────┼(parallel)► ledger ► policy ► explain ► route
                                        └► risk ─────┘
route: auto_approve → payment instruction (simulated)  |  needs_review → human queue  |  blocked

* every step's output is checkpointed to SQLite; on restart, unfinished runs resume from
  the first step that has not completed (steps are idempotent)
* each step has a timeout and one retry for unexpected errors; LLM-level retries, fallback
  models and circuit breakers live in the gateway
* every step emits trace events (latency, model, tokens, attempts) for the UI and evals
"""
from __future__ import annotations

import asyncio
import os
import time
import traceback
from datetime import date
from pathlib import Path
from typing import Awaitable, Callable

from . import config
from .agents import explainer, extractor, guard_agent, intake, matcher, policy, risk, validator
from .agents.base import Manifest, ToolBox
from .llm import Budget, LLMGateway
from .memory import VendorMemory
from .models import Invoice
from .store import Store

MANIFESTS: dict[str, Manifest] = {m.name: m for m in (
    intake.MANIFEST, guard_agent.MANIFEST, extractor.MANIFEST, validator.MANIFEST,
    matcher.MANIFEST, risk.MANIFEST, explainer.MANIFEST)}

STEP_TIMEOUT_S = 90


class Orchestrator:
    def __init__(self, store: Store, llm: LLMGateway, upload_dir: str | Path,
                 today: Callable[[], date] = date.today):
        self.s = store
        self.llm = llm
        self.mem = VendorMemory(store)
        self.upload_dir = Path(upload_dir)
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.today = today
        self.tasks: dict[str, asyncio.Task] = {}

    # ---- public API -------------------------------------------------------------------
    def submit(self, data: bytes, filename: str) -> str:
        import hashlib
        sha = hashlib.sha256(data).hexdigest()
        (self.upload_dir / f"{sha}.pdf").write_bytes(data)
        rid = self.s.new_run(filename[:120], sha, {"done": [], "sha256": sha})
        self.s.audit("uploader", "upload", rid, {"filename": filename[:120], "sha256": sha})
        return rid

    def start(self, rid: str) -> asyncio.Task:
        t = asyncio.create_task(self.process(rid))
        self.tasks[rid] = t
        return t

    async def resume_all(self) -> list[str]:
        ids = self.s.unfinished()
        for rid in ids:
            self.s.event(rid, "resume", "orchestrator", "info", detail={"msg": "resumed after restart"})
            self.start(rid)
        return ids

    # ---- the graph ------------------------------------------------------------------
    async def process(self, rid: str) -> dict:
        run = self.s.run(rid)
        st = run["state"]
        budget = Budget(max_tokens=config.RUN_TOKEN_BUDGET, used=int(st.get("tokens", 0)))
        done = st.setdefault("done", [])

        def tb(name: str) -> ToolBox:
            return ToolBox(MANIFESTS[name], store=self.s, memory=self.mem, llm=self.llm, budget=budget)

        try:
            if "intake" not in done:
                data = (self.upload_dir / f"{run['file_sha256']}.pdf").read_bytes()
                await self._step(rid, st, "intake", "intake", lambda: _sync(intake.run, data, run["filename"]))
                if st.get("failed"):
                    return st
            if "guard" not in done or "extract" not in done:
                jobs = []
                if "guard" not in done:
                    jobs.append(self._step(rid, st, "guard", "guard", lambda: guard_agent.run(st["intake"], tb("guard"))))
                if "extract" not in done:
                    jobs.append(self._step(rid, st, "extract", "extractor",
                                           lambda: extractor.run(st["intake"], tb("extractor"))))
                await asyncio.gather(*jobs)
            inv_d = (st.get("extract") or {}).get("invoice")
            if inv_d is None:
                st["failed"] = "could not read invoice"
            else:
                inv = Invoice.model_validate(inv_d)
                jobs = []
                if "validate" not in done:
                    jobs.append(self._step(rid, st, "validate", "validator",
                                           lambda: _sync(validator.run, inv, config.OUR_GSTIN, self.today(),
                                                         bool(st["extract"].get("degraded")))))
                if "match" not in done:
                    jobs.append(self._step(rid, st, "match", "matcher", lambda: _sync(matcher.run, inv, tb("matcher"))))
                if "risk" not in done:
                    self.s.x("DELETE FROM memory_proposals WHERE source_run=? AND status IN ('active','held','quarantined')", (rid,))
                    seen = [r["id"] for r in self.s.q("SELECT id FROM runs WHERE file_sha256=? AND id<>? AND created<?",
                                                       (run["file_sha256"], rid, run["created"]))]
                    jobs.append(self._step(rid, st, "risk", "risk", lambda: _sync(
                        risk.run, inv, rid, run["file_sha256"], st["intake"]["text"], tb("risk"), seen)))
                await asyncio.gather(*jobs)
                if inv.supplier_gstin:
                    self.s.x("INSERT OR REPLACE INTO ledger VALUES(?,?,?,?,?,?,?)",
                             (rid, inv.supplier_gstin, inv.invoice_no,
                              str(inv.invoice_date) if inv.invoice_date else None,
                              inv.grand_total, "pending", time.time()))
            await self._decide_and_route(rid, st, budget, tb)
        except Exception as e:  # never leave a run silently stuck
            st["failed"] = f"{type(e).__name__}: {e}"
            self.s.event(rid, "orchestrator", "orchestrator", "error",
                         detail={"error": st["failed"], "trace": traceback.format_exc()[-1500:]})
        if st.get("failed"):
            st["tokens"] = budget.used
            self.s.checkpoint(rid, "failed", st, status="needs_human", decision="needs_review")
        return st

    async def _decide_and_route(self, rid: str, st: dict, budget: Budget, tb) -> None:
        pr = policy.decide(st)
        st["policy"] = pr.model_dump()
        self.s.event(rid, "policy", "policy-gate", pr.decision, detail=st["policy"])
        findings = policy.all_findings(st)
        if "explain" not in st.get("done", []):
            await self._step(rid, st, "explain", "explainer", lambda: explainer.run(
                pr.decision, findings, (st.get("extract") or {}).get("invoice"), tb("explainer")))
        st["tokens"] = budget.used
        if pr.decision == "auto_approve":
            self._approve(rid, st, "auto-policy", "policy P0-all-clear")
        else:
            status = "blocked" if pr.decision == "blocked" else "awaiting_human"
            self.s.checkpoint(rid, "route", st, status=status, decision=pr.decision)

    async def _step(self, rid: str, st: dict, step: str, agent: str,
                    fn: Callable[[], Awaitable[dict]]) -> None:
        for attempt in (1, 2):
            t0 = time.monotonic()
            self.s.event(rid, step, agent, "start", detail={"attempt": attempt})
            try:
                out = await asyncio.wait_for(fn(), timeout=STEP_TIMEOUT_S)
            except ValueError as e:  # bad input: do not retry
                st["failed"] = str(e)
                self.s.event(rid, step, agent, "error", int((time.monotonic() - t0) * 1000), detail={"error": str(e)})
                return
            except Exception as e:
                self.s.event(rid, step, agent, "error", int((time.monotonic() - t0) * 1000),
                             detail={"error": f"{type(e).__name__}: {e}", "attempt": attempt})
                if attempt == 2:
                    raise
                continue
            ms = int((time.monotonic() - t0) * 1000)
            st[step] = out
            st["done"] = sorted(set(st.get("done", [])) | {step})
            codes = [f["code"] for f in out.get("findings", [])] if isinstance(out, dict) else []
            self.s.event(rid, step, agent, "ok", ms, model=out.get("model"), tokens=out.get("tokens", 0) or 0,
                         detail={"findings": codes, "attempts": out.get("attempts", [])[-6:],
                                 "degraded": out.get("degraded", False)})
            self.s.checkpoint(rid, step, st)
            return

    # ---- human + approval paths ---------------------------------------------------------
    def _approve(self, rid: str, st: dict, actor: str, note: str) -> None:
        inv = st["extract"]["invoice"]
        applied = self.mem.on_invoice_approved(rid, inv, actor)
        bank, ifsc = self.mem.trusted_bank(inv["supplier_gstin"])
        if bank:
            pay = {"status": "scheduled (simulation: no money moves in this demo)",
                   "amount": inv["grand_total"], "to_account": "X" * (len(bank) - 4) + bank[-4:],
                   "ifsc": ifsc, "source": "verified vendor memory (never the invoice)"}
        else:
            pay = {"status": "held: vendor has no human-verified bank account yet",
                   "amount": inv["grand_total"]}
        st["approval"] = {"by": actor, "note": note, "at": time.time(), "memory_applied": applied}
        st["payment"] = pay
        self.s.x("UPDATE ledger SET status='approved' WHERE run_id=?", (rid,))
        self.s.audit(actor, "approve", rid, {"note": note, "payment": pay})
        self.s.event(rid, "approve", actor, "ok", detail={"payment": pay["status"]})
        self.s.checkpoint(rid, "approved", st, status="approved",
                          decision="auto_approve" if actor == "auto-policy" else None)

    def human_approve(self, rid: str, approver: str, note: str) -> dict:
        run = self.s.run(rid)
        if not run or run["status"] != "awaiting_human":
            raise ValueError("only runs waiting for review can be approved; blocked runs must be rejected "
                             "or re-checked after the cause is fixed")
        if len(note.strip()) < 5:
            raise ValueError("a reviewer note is required")
        self._approve(rid, run["state"], approver, note)
        return self.s.run(rid)

    def human_reject(self, rid: str, approver: str, note: str) -> dict:
        run = self.s.run(rid)
        if not run or run["status"] not in ("awaiting_human", "blocked", "needs_human"):
            raise ValueError("run is not open")
        st = run["state"]
        st["rejection"] = {"by": approver, "note": note, "at": time.time()}
        self.s.x("UPDATE ledger SET status='rejected' WHERE run_id=?", (rid,))
        self.s.x("UPDATE memory_proposals SET status='rejected', decided_by=? WHERE source_run=? "
                 "AND status IN ('active','held','quarantined')", (approver, rid))
        self.s.audit(approver, "reject", rid, {"note": note})
        self.s.event(rid, "reject", approver, "ok", detail={"note": note})
        self.s.checkpoint(rid, "rejected", st, status="rejected", decision=run["decision"])
        return self.s.run(rid)

    async def recheck(self, rid: str, actor: str) -> dict:
        """Re-run the deterministic checks and policy (e.g. after a bank detail was verified)."""
        run = self.s.run(rid)
        if not run or run["status"] not in ("awaiting_human", "blocked"):
            raise ValueError("run is not open")
        st = run["state"]
        st["done"] = [d for d in st["done"] if d not in ("validate", "match", "risk", "explain")]
        self.s.audit(actor, "recheck", rid, {})
        self.s.checkpoint(rid, "recheck", st, status="running")
        return await self.process(rid)


async def _sync(fn, *args):
    return await asyncio.to_thread(fn, *args)
