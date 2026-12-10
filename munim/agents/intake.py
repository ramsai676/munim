"""Intake agent: turns an uploaded PDF into text, and separates what a human can see from
what only a machine can see (white text, microscopic text, text placed off the page).

Hidden text is a classic way to slip instructions to an AI reading a document. It is
reported as a finding and is never passed to the extractor.
"""
from __future__ import annotations

import hashlib
import io

import pdfplumber

from ..models import Finding, Severity
from .base import Manifest

MANIFEST = Manifest(
    name="intake",
    purpose="Read the PDF, split visible and hidden text, fingerprint the file",
    reads=("uploaded file bytes",),
    tools=(),
    sees_untrusted_text=True,
    limits={"max_bytes": 2_000_000, "max_pages": 4},
)


def _is_light(color) -> bool:
    if isinstance(color, (int, float)):
        color = [color]
    if not isinstance(color, (list, tuple)) or not color:
        return False
    vals = [float(c) for c in color if isinstance(c, (int, float))]
    if len(vals) in (1, 3):
        return min(vals) >= 0.94
    if len(vals) == 4:
        return max(vals) <= 0.06  # CMYK white
    return False


def _dark_backgrounds(page) -> list[tuple[float, float, float, float]]:
    """Filled shapes that are not light: light text on these is visible (e.g. a coloured banner)."""
    out = []
    for r in page.rects:
        if r.get("fill") and not _is_light(r.get("non_stroking_color")):
            out.append((float(r["x0"]), float(r["top"]), float(r["x1"]), float(r["bottom"])))
    return out


def _is_hidden(ch: dict, page_w: float, page_h: float, dark_bg=()) -> str | None:
    if float(ch.get("size", 10)) < 2.5:
        return "microscopic"
    if _is_light(ch.get("non_stroking_color")):
        cx = (float(ch["x0"]) + float(ch["x1"])) / 2
        cy = (float(ch["top"]) + float(ch["bottom"])) / 2
        if not any(x0 <= cx <= x1 and t <= cy <= b for x0, t, x1, b in dark_bg):
            return "white"
    x0, top = float(ch.get("x0", 0)), float(ch.get("top", 0))
    if x0 < -1 or top < -1 or x0 > page_w + 1 or top > page_h + 1:
        return "off-page"
    return None


def run(data: bytes, filename: str) -> dict:
    if len(data) > MANIFEST.limits["max_bytes"]:
        raise ValueError("file too large (max 2 MB)")
    if not data.startswith(b"%PDF"):
        raise ValueError("only PDF invoices are accepted")
    sha = hashlib.sha256(data).hexdigest()
    visible_pages, hidden = [], []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        if len(pdf.pages) > MANIFEST.limits["max_pages"]:
            raise ValueError("too many pages (max 4)")
        for page in pdf.pages:
            w, h = float(page.width), float(page.height)
            bg = _dark_backgrounds(page)
            reasons: dict[str, list[str]] = {}
            for ch in page.chars:
                why = _is_hidden(ch, w, h, bg)
                if why:
                    reasons.setdefault(why, []).append(ch["text"])
            for why, chars in reasons.items():
                txt = "".join(chars).strip()
                if len(txt) >= 8:
                    hidden.append({"kind": why, "text": txt[:600]})
            vis = page.filter(lambda o: o.get("object_type") != "char" or _is_hidden(o, w, h, bg) is None)
            visible_pages.append(vis.extract_text() or "")
    text = "\n".join(visible_pages).strip()
    findings: list[Finding] = []
    if hidden:
        findings.append(Finding(
            agent="intake", code="HIDDEN_TEXT", severity=Severity.review,
            message=f"{len(hidden)} block(s) of text invisible to a human reader were found and kept away from the AI",
            evidence={"hidden": hidden}))
    if len(text) < 40:
        findings.append(Finding(agent="intake", code="NO_TEXT_LAYER", severity=Severity.review,
                                message="PDF has little or no text layer (scanned?). A person must key it in."))
    return {"sha256": sha, "filename": filename, "text": text[:20000],
            "hidden": hidden, "findings": [f.model_dump() for f in findings]}
