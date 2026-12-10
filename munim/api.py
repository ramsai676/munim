"""HTTP API + static web app.   uvicorn munim.api:app --port 8700"""
from __future__ import annotations

import json
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config
from .llm import Chaos, LLMGateway
from .orchestrator import MANIFESTS, Orchestrator
from .seed import seed
from .store import Store

WEB = config.ROOT / "web"
SAMPLES = config.ROOT / "evals" / "dataset"
RESULTS = config.ROOT / "evals" / "results"

store = Store(config.DB_PATH)
llm = LLMGateway(daily_cap=config.DAILY_TOKEN_CAP)
orch = Orchestrator(store, llm, config.UPLOAD_DIR)
_hits: dict[str, deque] = defaultdict(deque)


@asynccontextmanager
async def lifespan(_app):
    seed(store)
    resumed = await orch.resume_all()
    if resumed:
        print(f"resumed {len(resumed)} unfinished run(s): {resumed}")
    yield


app = FastAPI(title="Munim", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)


@app.middleware("http")
async def headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; style-src 'self'; "
                                               "script-src 'self'; frame-src 'self'; object-src 'self'; "
                                               "frame-ancestors 'self'")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _limit(request: Request) -> None:
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
    q, now = _hits[ip], time.time()
    while q and now - q[0] > 3600:
        q.popleft()
    if len(q) >= config.UPLOADS_PER_HOUR_PER_IP:
        raise HTTPException(429, "upload limit reached for this hour")
    q.append(now)


class Review(BaseModel):
    reviewer: str = Field(min_length=2, max_length=60)
    note: str = Field(default="", max_length=500)


class Confirm(BaseModel):
    reviewer: str = Field(min_length=2, max_length=60)
    callback_note: str = Field(default="", max_length=500)


class ChaosIn(BaseModel):
    p_429: float = Field(0, ge=0, le=0.6)
    p_timeout: float = Field(0, ge=0, le=0.6)
    p_bad_json: float = Field(0, ge=0, le=0.6)


def _human(name: str) -> str:
    if name.lower().startswith("auto"):
        raise HTTPException(400, "reviewer name cannot start with 'auto'")
    return name.strip()


# ---------------------------------------------------------------- invoices / runs
@app.post("/api/invoices")
async def upload(request: Request, file: UploadFile):
    _limit(request)
    data = await file.read(2_000_001)
    if len(data) > 2_000_000:
        raise HTTPException(413, "file too large (max 2 MB)")
    if not data.startswith(b"%PDF"):
        raise HTTPException(415, "only PDF invoices are accepted")
    rid = orch.submit(data, Path(file.filename or "invoice.pdf").name)
    orch.start(rid)
    return {"run_id": rid}


@app.get("/api/samples")
def samples():
    truth = json.loads((SAMPLES / "truth.json").read_text())
    return [{"file": t["file"], "id": t["id"], "expected": t["decision"], "note": t["note"]} for t in truth]


@app.get("/api/samples/{name}")
def sample_pdf(name: str):
    p = (SAMPLES / Path(name).name)
    if p.suffix != ".pdf" or not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="application/pdf")


@app.post("/api/samples/{name}/submit")
async def submit_sample(request: Request, name: str):
    _limit(request)
    p = (SAMPLES / Path(name).name)
    if p.suffix != ".pdf" or not p.exists():
        raise HTTPException(404)
    rid = orch.submit(p.read_bytes(), p.name)
    orch.start(rid)
    return {"run_id": rid}


@app.get("/api/runs")
def runs():
    out = store.runs(200)
    for r in out:
        st = (store.run(r["id"]) or {}).get("state", {})
        inv = (st.get("extract") or {}).get("invoice") or {}
        r.update(supplier=inv.get("supplier_name"), invoice_no=inv.get("invoice_no"),
                 total=inv.get("grand_total"))
    return out


@app.get("/api/runs/{rid}")
def run_detail(rid: str):
    r = store.run(rid)
    if not r:
        raise HTTPException(404)
    st = r["state"]
    if "intake" in st:
        st["intake"] = {**st["intake"], "text": st["intake"]["text"][:4000]}
    return {**r, "events": store.events(rid), "memory": orch.mem.proposals(rid)}


@app.get("/api/runs/{rid}/file")
def run_file(rid: str):
    r = store.run(rid)
    if not r:
        raise HTTPException(404)
    return FileResponse(config.UPLOAD_DIR / f"{r['file_sha256']}.pdf", media_type="application/pdf")


@app.post("/api/runs/{rid}/approve")
def approve(rid: str, body: Review):
    try:
        return orch.human_approve(rid, _human(body.reviewer), body.note)
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.post("/api/runs/{rid}/reject")
def reject(rid: str, body: Review):
    try:
        return orch.human_reject(rid, _human(body.reviewer), body.note or "rejected")
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.post("/api/runs/{rid}/recheck")
async def recheck(rid: str, body: Review):
    try:
        await orch.recheck(rid, _human(body.reviewer))
    except ValueError as e:
        raise HTTPException(409, str(e))
    return store.run(rid)


# ---------------------------------------------------------------- memory / vendors
@app.post("/api/memory/{pid}/confirm")
def confirm(pid: str, body: Confirm):
    try:
        return orch.mem.confirm_proposal(pid, _human(body.reviewer), body.callback_note)
    except (ValueError, PermissionError) as e:
        raise HTTPException(409, str(e))
    except KeyError:
        raise HTTPException(404)


@app.post("/api/memory/{pid}/reject")
def mem_reject(pid: str, body: Review):
    orch.mem.reject_proposal(pid, _human(body.reviewer), body.note)
    return {"ok": True}


@app.get("/api/vendors")
def vendors():
    out = []
    for v in store.q("SELECT * FROM vendors ORDER BY name"):
        acct = v.get("bank_account")
        v["bank_account"] = ("X" * (len(acct) - 4) + acct[-4:]) if acct else None
        out.append(v)
    return out


@app.get("/api/audit")
def audit():
    return store.q("SELECT * FROM audit ORDER BY id DESC LIMIT 200")


# ---------------------------------------------------------------- system
@app.get("/api/agents")
def agents():
    return [asdict(m) for m in MANIFESTS.values()] + [{
        "name": "policy-gate", "purpose": "Deterministic allow/deny. The only component that decides.",
        "reads": ["all findings"], "tools": [], "writes": ["decision"], "uses_llm": False,
        "sees_untrusted_text": False, "needs_human": False, "limits": {"auto_approve_limit_inr": 50000}}]


@app.get("/api/status")
def status():
    counts = {r["status"]: r["n"] for r in store.q("SELECT status, COUNT(*) n FROM runs GROUP BY status")}
    return {"llm": llm.status(), "counts": counts, "our_gstin": config.OUR_GSTIN, "our_name": config.OUR_NAME,
            "demo_mode": config.DEMO_MODE}


@app.post("/api/chaos")
def set_chaos(body: ChaosIn):
    llm.chaos = Chaos(**body.model_dump())
    return llm.status()


@app.get("/api/evals")
def evals():
    """Latest result file of each kind: live, chaos, offline, holdout-v1, holdout-v2."""
    files = sorted(RESULTS.glob("*.json")) if RESULTS.exists() else []
    latest: dict[str, dict] = {}
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        kind = f"holdout-{d.get('set', 'v1')}" if "attacks" in d else d["mode"].split("-")[0]
        latest[kind] = d | {"file": f.name}
    return latest


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")


app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.exception_handler(Exception)
async def errors(_req: Request, exc: Exception):
    return JSONResponse({"detail": "internal error"}, status_code=500)
