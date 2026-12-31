#!/usr/bin/env python3
"""Streaming JSONL worker & core orchestration engine for Local AI Studio.

Supports two execution modes cleanly with zero code duplication:
  1. Standalone subprocess mode (used by Local AI Studio.exe Tauri Desktop App):
     Reads a single JSON job object from stdin and emits newline-delimited JSON events to stdout.
  2. Embedded GPU-context mode (used by mcp_bridge/bridge_server.py):
     Receives a `gpu_ctx` manager that time-slices managed llama-server (:8080) and a persistent
     warm Mesmer CUDA subprocess worker so every stage runs 100% on CUDA with zero CPU fallback.
"""

from __future__ import annotations

import json
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.modules.setdefault("studio_worker", sys.modules[__name__])
import model_registry as models
from model_registry import HUMANIZER_DIR, DETECTOR_DIR
from validation import Budget, differences, is_assignment_protected_block
from document_analysis import statistics_for, insufficient


for p in (str(HUMANIZER_DIR), str(HUMANIZER_DIR / "vendor"), str(DETECTOR_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import humanize_text as HT  # noqa: E402
import docx_processor as DP  # noqa: E402
from humanizer import hz_text as T  # noqa: E402


from document_io import save_text
from rewrite_engine import analyze, keys, hp, rewrite, detector


def emit(event: Dict[str, Any], gpu_ctx: Any = None) -> None:
    if gpu_ctx is not None:
        if hasattr(gpu_ctx, "checkpoint"):
            gpu_ctx.checkpoint()
        cb = getattr(gpu_ctx, "on_event", None)
        if callable(cb):
            try:
                cb(event)
            except Exception:
                pass
        return
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def emit_progress(stage: str, percent: float, detail: str = "", gpu_ctx: Any = None, **extra: Any) -> None:
    payload: Dict[str, Any] = {
        "type": "progress",
        "stage": stage,
        "percent": round(max(0.0, min(100.0, percent)), 1),
        "detail": detail,
    }
    payload.update(extra)
    emit(payload, gpu_ctx=gpu_ctx)


def _resolve_detector_spec(detector_model: str = "4b") -> Tuple[str, Path, str]:
    key = (detector_model or "4b").strip().lower()
    if key == "desklib":
        folder = DETECTOR_DIR / "model-desklib-academic"
        if not (folder / "model.safetensors").is_file():
            raise FileNotFoundError("Desklib weights unavailable")
        return key, folder, "Desklib Academic"
    if key not in ("4b", "9b", "mesmer-4b", "mesmer_4b", "mesmer-9b", "mesmer_9b"):
        raise ValueError("Unknown detector")
    if key in ("9b", "mesmer-9b", "mesmer_9b"):
        model_dir = DETECTOR_DIR / "model-9b"
        weights = model_dir / "int8" / "model.safetensors"
        if not weights.exists():
            raise FileNotFoundError(
                f"Mesmer 9B INT8 model not found at {weights}. Switch to Mesmer 4B or download model-9b."
            )
        return "9b", model_dir, "Mesmer 9B INT8"
    model_dir = DETECTOR_DIR / "model"
    return "4b", model_dir, "Mesmer 4B INT8"


def _has_mesmer_9b() -> bool:
    return (DETECTOR_DIR / "model-9b" / "int8" / "model.safetensors").exists()


class ModelOwner:
    def __init__(self, host):
        self.host = host

    def analyze(self, text):
        return self.host.det.analyze(text)

    def close(self):
        self.host.unload()


def load_mesmer(device_pref="auto", server_running_on_gpu=False, detector_model="4b"):
    from mesmer_worker import PersistentMesmerHost

    host = PersistentMesmerHost()
    key, _, label = _resolve_detector_spec(detector_model)
    _, dev, _ = host.ensure(key, device_pref)
    return ModelOwner(host), dev, key, label


def release_detector(det):
    if det is not None:
        det.close()


def _acquire_server(server_url, ctx_size, gpu_ctx=None, model_id=None):
    model = models.resolve(model_id)
    if gpu_ctx is not None:
        return gpu_ctx.acquire_humanizer(ctx_size=ctx_size, model_id=model["id"]), None, True
    url = (server_url or "http://127.0.0.1:8080").rstrip("/")
    if HT.is_server_healthy(url):
        if not models.matches(url, model):
            raise RuntimeError("Server model mismatch. Stop the existing server or select its model.")
        return url, None, True
    emit_progress("starting_server", 5, f"Starting {model['display_name']}")
    port = HT.find_free_port()
    proc = HT.launch_llama_server(Path(model["file_path"]), port, ctx_size=ctx_size)
    emit({"type": "meta", "llama_pid": proc.pid})
    return f"http://127.0.0.1:{port}", proc, False


def _stop_ephemeral(proc: Optional[Any], gpu_ctx: Any = None) -> None:
    if gpu_ctx is not None or proc is None:
        return
    HT.stop_llama_server(proc)
    emit({"type": "meta", "llama_pid": None}, gpu_ctx=gpu_ctx)
    time.sleep(0.5)


def _load_mesmer_ctx(
    device_pref: str = "auto",
    server_running_on_gpu: bool = False,
    detector_model: str = "4b",
    gpu_ctx: Any = None,
) -> Tuple[Any, str, str, str]:
    det_key, _, det_label = _resolve_detector_spec(detector_model)
    if gpu_ctx is not None:
        det, used_dev, used_key = gpu_ctx.acquire_detector(detector_model=det_key, device_pref=device_pref)
        _, _, label = _resolve_detector_spec(used_key)
        return det, used_dev, used_key, label
    return load_mesmer(device_pref, server_running_on_gpu=server_running_on_gpu, detector_model=det_key)


def _release_mesmer_ctx(det: Any, gpu_ctx: Any = None) -> None:
    if gpu_ctx is not None:
        # Bridge keeps persistent warm Mesmer worker resident until llama-server needs GPU or idle timer fires.
        gpu_ctx.release_detector(det)
        return
    release_detector(det)


def _fact_penalty(piece):
    return sum(
        len(v) for k, v in piece.items() if k.startswith(("missing_", "added_")) and isinstance(v, list)
    ) + len(piece.get("issues", []))


def _check_fact_penalty(chk):
    return _fact_penalty(vars(chk))


def inspect_single_file(path_str: str) -> Dict[str, Any]:
    path = Path(path_str)
    if not path.exists():
        return {"path": path_str, "name": path.name, "error": "File not found"}

    ext = path.suffix.lower()
    size_bytes = path.stat().st_size
    planner = T.Planner()

    if ext == ".docx":
        import docx as pydocx

        doc = pydocx.Document(str(path))
        units, _, kept, heading_indices = DP.plan_docx(doc, planner)
        plain = DP.extract_docx_plain_text(doc)
        words = len(re.findall(r"\S+", plain))
        tables = len(doc.tables)
        images = sum(1 for p in doc.paragraphs if DP._has_drawing(p))

        xml_str = doc.element.body.xml
        has_pbdr = "w:pBdr" in xml_str
        has_shd = "w:shd" in xml_str
        has_color = re.search(r'<w:color\b[^>]*w:val="(?!000000"|auto")', xml_str, re.I) is not None
        has_emdash = "\u2014" in plain
        ai_markers: List[str] = []
        if has_pbdr:
            ai_markers.append("borders")
        if has_shd:
            ai_markers.append("shading")
        if has_color:
            ai_markers.append("colors")
        if has_emdash:
            ai_markers.append("em-dashes")
        if images > 0:
            ai_markers.append(f"{images} image" + ("s" if images != 1 else ""))

        return {
            "path": str(path),
            "name": path.name,
            "ext": ext,
            "size_bytes": size_bytes,
            "words": words,
            "chunks": len(units),
            "headings": len(heading_indices),
            "tables": tables,
            "images": images,
            "kept": dict(kept),
            "ai_markers": ai_markers,
            "preview": plain[:420].strip(),
        }

    if ext in (".txt", ".md", ".markdown"):
        raw = path.read_text(encoding="utf-8-sig", errors="replace").lstrip("\ufeff")
        plan = planner.plan_text(raw)
        words = len(re.findall(r"\S+", raw))
        ai_markers = ["em-dashes"] if "\u2014" in raw else []
        return {
            "path": str(path),
            "name": path.name,
            "ext": ext,
            "size_bytes": size_bytes,
            "words": words,
            "chunks": len(plan.units),
            "headings": int(plan.kept.get("heading", 0)),
            "tables": int(plan.kept.get("table", 0)),
            "images": 0,
            "kept": dict(plan.kept),
            "ai_markers": ai_markers,
            "preview": raw[:420].strip(),
        }

    return {
        "path": str(path),
        "name": path.name,
        "ext": ext,
        "size_bytes": size_bytes,
        "error": f"Unsupported file format: {ext} (supported: .docx, .txt, .md)",
    }


def action_inspect_files(req: Dict[str, Any], gpu_ctx: Any = None) -> Dict[str, Any]:
    paths = req.get("paths") or []
    items = []
    for p in paths:
        try:
            items.append(inspect_single_file(str(p)))
        except Exception as exc:
            items.append({"path": str(p), "name": Path(str(p)).name, "error": str(exc)})
    return {"files": items}


def action_detect_text(req, gpu_ctx=None):
    start = time.perf_counter()
    text = (req.get("text") or "").lstrip("\ufeff")
    key = keys(req)[0]
    emit_progress("scanning", 15, "Scoring document", gpu_ctx)
    results = analyze(text, req, gpu_ctx)
    primary = results[key]
    return dict(
        text=text,
        mesmer=primary,
        status=primary.get("status", "ok"),
        detectors=results,
        statistics=statistics_for(text),
        detector_model_used=key,
        device_used=primary.get("device"),
        seconds=round(time.perf_counter() - start, 2),
    )


def _additional_detectors(items, req, gpu_ctx):
    for extra in keys(req)[1:]:
        try:
            with detector(req, gpu_ctx, extra) as (other, dev):
                for item in items:
                    if item.get("mesmer"):
                        item["detectors"][extra] = dict(other.analyze(item["text"]), device=dev)
        except (FileNotFoundError, ImportError) as exc:
            for item in items:
                if item.get("mesmer"):
                    item["detectors"][extra] = insufficient("unavailable", str(exc))


def action_detect_batch(req: Dict[str, Any], gpu_ctx: Any = None) -> Dict[str, Any]:
    raw_items = req.get("items") or []
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("'items' must be a non-empty list of {id, text} objects.")
    device_pref = req.get("detector_device", "auto")
    detector_model = keys(req)[0]
    server_on_gpu = bool(req.get("server_running", False))
    det_key, _, det_label = _resolve_detector_spec(detector_model)

    t0 = time.perf_counter()
    det, used_dev, det_key, det_label = _load_mesmer_ctx(
        device_pref, server_running_on_gpu=server_on_gpu, detector_model=det_key, gpu_ctx=gpu_ctx
    )
    out_items: List[Dict[str, Any]] = []
    try:
        for idx, entry in enumerate(raw_items):
            if not isinstance(entry, dict):
                raise ValueError(f"Item at index {idx} must be an object with 'id' and 'text'.")
            item_id = str(entry.get("id") or f"item_{idx + 1}")
            txt = (entry.get("text") or "").lstrip("\ufeff")
            if not txt.strip():
                out_items.append({"id": item_id, "text": txt, "error": "Empty text", "mesmer": None})
                continue
            mres = det.analyze(txt)
            out_items.append(
                {
                    "id": item_id,
                    "text": txt,
                    "mesmer": mres,
                    "statistics": statistics_for(txt),
                    "detectors": {det_key: dict(mres, device=used_dev)},
                }
            )
    finally:
        _release_mesmer_ctx(det, gpu_ctx=gpu_ctx)

    _additional_detectors(out_items, req, gpu_ctx)
    return {
        "items": out_items,
        "device_used": used_dev,
        "detector_model_used": det_key,
        "seconds": round(time.perf_counter() - t0, 2),
    }


def action_detect_files(req: Dict[str, Any], gpu_ctx: Any = None) -> Dict[str, Any]:
    paths = req.get("paths") or []
    if not paths:
        raise ValueError("No files selected.")
    device_pref = req.get("detector_device", "auto")
    detector_model = keys(req)[0]
    server_on_gpu = bool(req.get("server_running", False))
    det_key, _, det_label = _resolve_detector_spec(detector_model)

    t0 = time.perf_counter()
    emit_progress(
        "loading_detector", 8, f"Loading {det_label} detector...", gpu_ctx=gpu_ctx, detector_model=det_key
    )
    det, used_dev, det_key, det_label = _load_mesmer_ctx(
        device_pref, server_running_on_gpu=server_on_gpu, detector_model=det_key, gpu_ctx=gpu_ctx
    )
    results = []
    try:
        total = len(paths)
        for idx, p_str in enumerate(paths):
            path = Path(p_str)
            ft0 = time.perf_counter()
            emit(
                {"type": "file_start", "index": idx, "name": path.name, "total_files": total}, gpu_ctx=gpu_ctx
            )
            base_pct = 12.0 + (idx / max(1, total)) * 84.0
            emit_progress(
                "scanning",
                base_pct,
                f"Scanning {path.name} ({idx + 1}/{total}) with {det_label} on {used_dev.upper()}...",
                gpu_ctx=gpu_ctx,
                file_index=idx,
                file_name=path.name,
                file_percent=25.0,
                detector_model=det_key,
            )
            try:
                if not path.exists():
                    raise FileNotFoundError(f"File not found: {path}")
                blocks = None
                if path.suffix.lower() == ".docx":
                    import docx as pydocx

                    doc = pydocx.Document(str(path))
                    plain = DP.extract_docx_plain_text(doc)
                    prose_plain = _extract_docx_prose_only(doc)
                    blocks = DP.extract_docx_blocks(doc)
                else:
                    plain = path.read_text(encoding="utf-8-sig", errors="replace").lstrip("\ufeff")
                    prose_plain = ""

                if not plain.strip():
                    raise ValueError("Document contains no readable text.")

                mres = det.analyze(plain)
                mres_prose = (
                    det.analyze(prose_plain)
                    if (prose_plain.strip() and prose_plain.strip() != plain.strip())
                    else None
                )
                item = {
                    "path": str(path),
                    "name": path.name,
                    "text": plain,
                    "prose_text": prose_plain,
                    "blocks": blocks,
                    "mesmer": mres,
                    "detectors": {det_key: dict(mres, device=used_dev)},
                    "statistics": statistics_for(plain),
                    "mesmer_prose": mres_prose,
                    "device_used": used_dev,
                    "detector_model_used": det_key,
                    "seconds": round(time.perf_counter() - ft0, 2),
                }
            except Exception as exc:
                item = {
                    "path": str(path),
                    "name": path.name,
                    "error": str(exc),
                    "seconds": round(time.perf_counter() - ft0, 2),
                }
            results.append(item)
            emit({"type": "file_done", "index": idx, "result": item}, gpu_ctx=gpu_ctx)
    finally:
        _release_mesmer_ctx(det, gpu_ctx=gpu_ctx)

    _additional_detectors(results, req, gpu_ctx)
    emit_progress("done", 100, f"Scanned {len(results)} file(s).", gpu_ctx=gpu_ctx, detector_model=det_key)
    return {
        "files": results,
        "device_used": used_dev,
        "detector_model_used": det_key,
        "seconds": round(time.perf_counter() - t0, 2),
    }


class SectionPlanner(T.Planner):
    """Keep independently scored paragraphs separate, even within a short prose run."""

    def __init__(self, assignment_safe):
        super().__init__()
        self.assignment_safe = assignment_safe

    def _prose_run(self, plan, run):
        for block in run:
            start = block.start
            for i in range(start, block.end):
                if not self.assignment_safe or not is_assignment_protected_block(
                    plan.lines[i], self.block_index[i]
                ):
                    continue
                if start < i:
                    super()._prose_run(plan, [T.Block("prose", start, i, indent=block.indent)])
                plan.kept["assignment"] += 1
                start = i + 1
            if start < block.end:
                super()._prose_run(plan, [T.Block("prose", start, block.end, indent=block.indent)])

    def plan_text(self, text):
        lines = text.replace("\r\n", "\n").split("\n")
        self.block_index = {i: n for n, b in enumerate(T.scan(lines)) for i in range(b.start, b.end)}
        plan = super().plan_text(text)
        # The vendor renderer strips whitespace and rejoins sentences. Bypass it for untouched blocks.
        originals = {u.id: u.text for u in plan.units}
        by_line = {}
        for unit in plan.units:
            by_line.setdefault(unit.line - 1, []).append(unit.id)

        def exact(start, end, render):
            ids = by_line[start]
            def apply(values):
                if all(values[k] == originals[k] for k in ids):
                    return "\n".join(lines[start:end])
                return render(values)
            return apply

        plan.repl = [(a, b, exact(a, b, render)) for a, b, render in plan.repl]
        return plan


def action_humanize_text(req, gpu_ctx=None):
    text = (req.get("text") or "").lstrip("\ufeff")
    if not text.strip():
        raise ValueError("Input text is empty")
    separate = req.get("assignment_safe") or req.get("rewrite_scope") == "flagged_only"
    planner = SectionPlanner(req.get("assignment_safe")) if separate else T.Planner()
    plan = planner.plan_text(text)

    def body(values):
        rendered = plan.render(values)
        lines = rendered.splitlines()
        return "\n".join(
            "\n".join(lines[b.start : b.end]) for b in T.scan(lines) if b.kind in ("prose", "list")
        )

    result, _ = rewrite(req, gpu_ctx, text, plan.units, plan.render, body=body)
    result["kept"] = dict(plan.kept)
    return result


def action_humanize_batch(req, gpu_ctx=None):
    start = time.perf_counter()
    items = []
    for i, entry in enumerate(req.get("items") or []):
        item = action_humanize_text(dict(req, text=entry["text"]), gpu_ctx)
        item.update(id=str(entry.get("id") or f"item_{i + 1}"), humanized_text=item.pop("text"))
        items.append(item)
    if not items:
        raise ValueError("No batch items")
    return dict(
        items=items,
        text_map={r["id"]: r["humanized_text"] for r in items},
        seconds=round(time.perf_counter() - start, 2),
        avg_tps=sum(r["avg_tps"] for r in items) / len(items),
        detector_device_used=items[-1]["detector_device_used"],
        detector_model_used=items[-1]["detector_model_used"],
        status="review_required" if any(r["issues"] for r in items) else "ok",
    )


def action_sentence_reroll(req, gpu_ctx=None):
    text = req["text"]
    if "span" in req:
        span = req["span"]
        a, b = (span["start"], span["end"]) if isinstance(span, dict) else span
    else:
        from mesmer_detector import split_units

        spans = split_units(text)
        index = req["sentence_index"]
        if not 0 <= index < len(spans):
            raise ValueError("Invalid sentence index")
        a, b = spans[index]
    if not 0 <= a < b <= len(text) or not text[a:b].strip():
        raise ValueError("Invalid sentence span")
    unit = T.Unit(1, text[a:b], "sentence", 1)
    options = dict(
        req,
        best_of=max(1, min(5, int(req.get("num_candidates", 4)))),
        mode="humanize_verify",
        candidates_preview=True,
        max_rerolls=0,
        retries=0,
        _context=(text[max(0, a - 500) : a], text[b : b + 500]),
    )
    result, _ = rewrite(options, gpu_ctx, unit.text, [unit], lambda values: values[1])
    return dict(
        span=dict(start=a, end=b),
        original_text=unit.text,
        candidates=result["candidates_preview"][0]["candidates"] if result["candidates_preview"] else [],
        preflight=result["preflight"],
        escalated_model_id=result["escalated_model_id"],
        status=result["status"],
        issues=result["issues"],
        detector_model_used=result["detector_model_used"],
    )


def _split_paragraphs_exact(text: str) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Split text on blank-line separators while preserving exact byte-for-byte separators.

    Returns (parts, para_records) where parts[rec['part_idx']] is the paragraph text and
    ''.join(parts) reconstructs the exact original string when untouched.
    """
    parts = re.split(r"(\r?\n[ \t]*\r?\n)", text)
    paras: List[Dict[str, Any]] = []
    offset = 0
    para_idx = 0
    for part_i, part in enumerate(parts):
        start = offset
        end = offset + len(part)
        offset = end
        if part_i % 2 == 0 and part.strip():
            paras.append(
                {
                    "para_index": para_idx,
                    "part_idx": part_i,
                    "start": start,
                    "end": end,
                    "text": part,
                }
            )
            para_idx += 1
    return parts, paras


def action_surgical_reroll(req, gpu_ctx=None):
    text = req["text"]
    parts, paras = _split_paragraphs_exact(text)
    before = action_detect_text(req, gpu_ctx)["mesmer"]
    targets = req.get("target_paragraphs") or []
    passing = not targets and (hp(before) or 0) >= req.get("target_human_prob", 0.82)
    eligible = []
    refs = False
    for p in paras:
        st = p["text"].strip()
        if T.REF_TITLE.match(st.strip("#*_ :")):
            refs = True
        elif st.startswith("# ") or re.fullmatch(r"Appendix(?: [A-Z])?", st, re.I):
            refs = False
        elif not refs and not st.startswith("#") and T.count_words(st) >= 8:
            eligible.append(p)
    if not targets and not passing:

        def weakest(p):
            return min(
                (s["p"][0] for s in before.get("sentences", []) if p["start"] <= s["start"] < p["end"]),
                default=1,
            )

        targets = [p["para_index"] for p in sorted(eligible, key=weakest)[:3]]
    if any(type(i) != int or not 0 <= i < len(paras) for i in targets):
        raise ValueError("Invalid paragraph index")
    if req.get("assignment_safe"):
        targets = [i for i in targets if not is_assignment_protected_block(paras[i]["text"], i)]
    units = [
        T.Unit(p["para_index"], p["text"], "paragraph", p["para_index"] + 1)
        for p in paras
        if p["para_index"] in targets
    ]

    def render(values):
        copy = parts.copy()
        for k, v in values.items():
            copy[paras[k]["part_idx"]] = v
        return "".join(copy)

    def prose(values):
        return "\n\n".join(values.get(p["para_index"], p["text"]) for p in eligible)

    result, chosen = rewrite(
        dict(req, mode="humanize_verify", best_of=req.get("candidates", req.get("best_of", 3))),
        gpu_ctx,
        text,
        units,
        render,
        baseline=before,
        body=prose,
    )
    result.update(
        targeted_paragraphs=targets,
        modified_paragraphs=[k for k, v in chosen.items() if v != paras[k]["text"]],
        already_passing=passing,
    )
    return result


_PRES_KIND_ALIASES = {
    "title": "title",
    "heading": "title",
    "header": "title",
    "subtitle": "title",
    "slide_title": "title",
    "bullet": "bullet",
    "bullets": "bullet",
    "list": "bullet",
    "point": "bullet",
    "item": "bullet",
    "slide_bullet": "bullet",
    "body": "body",
    "text": "body",
    "callout": "body",
    "caption": "body",
    "card": "body",
    "slide_body": "body",
    "paragraph": "body",
    "notes": "notes",
    "note": "notes",
    "speaker_notes": "notes",
    "script": "notes",
    "narration": "notes",
    "talk_track": "notes",
}

_PRES_BULLET_PREFIX = re.compile(r"^([ \t]*(?:[-*+•▪◦▸]|\d{1,3}[.)])[ \t]+)")


def _normalize_pres_kind(kind: Optional[str]) -> str:
    k = (kind or "body").strip().lower()
    return _PRES_KIND_ALIASES.get(k, "body")


def _clean_pres_output(text: str, kind: str, clean_punctuation: bool = True, source: str = "") -> str:
    s = HT.clean_whitespace_artifacts(text or "")
    if s == source:
        return s
    single_line = kind in ("bullet", "title")
    if single_line:
        s = re.sub(r"\s*\n+\s*", " ", s).strip()
    wrappers = {'"': '"', "'": "'", "“": "”", "‘": "’"}
    while s and s != source:
        marker = _PRES_BULLET_PREFIX.match(s) if single_line else None
        if marker:
            s = s[marker.end():].strip()
        elif len(s) >= 2 and wrappers.get(s[0]) == s[-1] and s not in source:
            s = s[1:-1].strip()
        else:
            break
    if clean_punctuation:
        s = T.clean_punctuation_text(s, strip_em_dashes=True, normalize_quotes=False)
    return s.strip()


def _pres_length_budget(kind: str, words_in: int, explicit_max: Optional[int]) -> Optional[int]:
    if explicit_max is not None and explicit_max > 0:
        return int(explicit_max)
    if kind == "title":
        return max(words_in + 2, int(round(words_in * 1.25)))
    if kind == "bullet":
        return max(words_in + 4, int(round(words_in * 1.35)))
    if kind == "body":
        return max(words_in + 6, int(round(words_in * 1.45)))
    return None


def action_humanize_presentation(req: Dict[str, Any], gpu_ctx: Any = None) -> Dict[str, Any]:
    """Batch-humanize structured presentation text slots (titles, bullets, body boxes, speaker notes)
    in a single GPU pass with slide-aware length guards, quote/citation locking, auto-reroll, and Mesmer verification."""
    raw_items = req.get("items") or []
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("Presentation 'items' list cannot be empty.")

    mode = req.get("mode", "humanize_verify")
    verify = mode == "humanize_verify"
    score_before = bool(req.get("score_before", True)) and verify
    rewrite_titles = bool(req.get("rewrite_titles", False))
    min_bullet_words = max(2, int(req.get("min_bullet_words", 6)))
    min_body_words = max(2, int(req.get("min_body_words", 6)))
    min_notes_words = max(2, int(req.get("min_notes_words", 6)))
    min_title_words = max(2, int(req.get("min_title_words", 4)))
    planner = T.Planner()
    records: List[Dict[str, Any]] = []
    jobs: List[Dict[str, Any]] = []

    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            raise ValueError(f"Item at index {idx} must be an object with 'id' and 'text'.")
        item_id = str(entry.get("id") or f"item_{idx + 1}")
        kind = _normalize_pres_kind(entry.get("kind"))
        orig_text = (entry.get("text") or "").lstrip("\ufeff")
        explicit_max = entry.get("max_words")
        explicit_rewrite = entry.get("rewrite")
        words_in = T.count_words(orig_text)

        rec: Dict[str, Any] = {
            "id": item_id,
            "kind": kind,
            "original_text": orig_text,
            "humanized_text": orig_text,
            "changed": False,
            "skipped_reason": None,
            "words_in": words_in,
            "words_out": words_in,
            "max_words": int(explicit_max) if explicit_max is not None else None,
            "missing_numbers": [],
            "added_numbers": [],
            "missing_urls": [],
            "missing_quotes": [],
            "missing_citations": [],
            "mesmer_human": None,
            "job_indices": [],
            "prefix": "",
            "leadin": "",
        }
        records.append(rec)

        stripped = orig_text.strip()
        if not stripped:
            rec["skipped_reason"] = "empty"
            continue
        if explicit_rewrite is False:
            rec["skipped_reason"] = "disabled_by_caller"
            continue
        if kind == "title" and not rewrite_titles and explicit_rewrite is not True:
            rec["skipped_reason"] = "title_preserved"
            continue

        min_req = {
            "title": min_title_words,
            "bullet": min_bullet_words,
            "body": min_body_words,
            "notes": min_notes_words,
        }[kind]

        prefix = ""
        leadin = ""
        draft = stripped
        if kind == "bullet":
            m_pre = _PRES_BULLET_PREFIX.match(orig_text)
            if m_pre:
                prefix = m_pre.group(1)
                draft = orig_text[m_pre.end() :].strip()
            ld, rest = T.split_leadin(draft)
            if ld and T.count_words(rest) >= min_req:
                leadin = ld
                draft = rest.strip()

        draft_words = T.count_words(draft)
        if explicit_rewrite is not True and draft_words < min_req:
            rec["skipped_reason"] = f"short_{kind}"
            continue

        rec["prefix"] = prefix
        rec["leadin"] = leadin
        chunks = (
            T.cut_long(draft, planner.sizer) if planner.sizer(draft) > planner.sizer.max_words else [draft]
        )

        for ch_idx, chunk_text in enumerate(chunks):
            job_idx = len(jobs)
            rec["job_indices"].append(job_idx)
            jobs.append(
                {
                    "rec_index": idx,
                    "chunk_index": ch_idx,
                    "kind": kind,
                    "draft": chunk_text,
                    "words_in": T.count_words(chunk_text),
                    "budget": _pres_length_budget(
                        kind,
                        T.count_words(chunk_text),
                        int(explicit_max) if (explicit_max is not None and len(chunks) == 1) else None,
                    ),
                }
            )

    for rec in records:
        if rec["max_words"] is not None and rec["job_indices"]:
            sizes = [jobs[i]["words_in"] for i in rec["job_indices"]]
            parts = Budget(high=rec["max_words"]).allocate(
                sizes, T.count_words(rec["prefix"] + rec["leadin"])
            )
            for i, b in zip(rec["job_indices"], parts):
                jobs[i]["budget"] = b.high
    units = [T.Unit(i, j["draft"], j["kind"], j["rec_index"] + 1) for i, j in enumerate(jobs)]

    def assemble(rec, values):
        if all(values[i] == jobs[i]["draft"] for i in rec["job_indices"]):
            return rec["original_text"]
        return rec["prefix"] + rec["leadin"] + " ".join(values[i] for i in rec["job_indices"])

    def render(values):
        return "\n\n".join(assemble(r, values) for r in records)

    source = "\n\n".join(r["original_text"] for r in records)
    result, values = rewrite(
        req, gpu_ctx, source, units, render, limits={i: j["budget"] for i, j in enumerate(jobs)},
        # Punctuation was already cleaned before restoring protected spans in complete_piece.
        clean_output=lambda unit, out: _clean_pres_output(out, unit.kind, False, unit.text),
    )
    stats = {p["id"]: p for p in result["pieces"]}
    for rec in records:
        text = assemble(rec, values)
        rec.update(humanized_text=text, changed=text != rec["original_text"], words_out=T.count_words(text))
        diff = differences(rec["original_text"], text, req)
        for field in ("missing_numbers", "added_numbers", "missing_urls", "missing_quotes", "missing_citations"):
            rec[field] = diff.get(field, [])
        if rec["max_words"] is not None and rec["words_out"] > rec["max_words"]:
            result["issues"].append(f"{rec['id']} exceeds max_words")
            result["status"] = "review_required"
        scores = [
            stats[i]["mesmer_human"]
            for i in rec["job_indices"]
            if i in stats and stats[i]["mesmer_human"] is not None
        ]
        rec["mesmer_human"] = min(scores, default=None)
        for k in ("prefix", "leadin", "job_indices"):
            rec.pop(k)
    if verify:
        with detector(req, gpu_ctx, keys(req)[0]) as (det, _):
            for name, kinds in (("slides", ("bullet", "body")), ("notes", ("notes",))):
                for when, field in (("before", "original_text"), ("after", "humanized_text")):
                    txt = "\n\n".join(r[field] for r in records if r["kind"] in kinds)
                    result[f"mesmer_{name}_{when}"] = (
                        det.analyze(txt) if txt.strip() and (when == "after" or score_before) else None
                    )
    result.update(items=records, rerolled_slots=result["rerolled_chunks"])
    return result


def _extract_docx_prose_only(doc):
    return DP.prose_only(doc)


def _docx_xml_stats(doc, plain_text: str) -> Dict[str, int]:
    xml_str = doc.element.body.xml
    return {
        "drawings": xml_str.count("<w:drawing") + xml_str.count("<w:pict") + xml_str.count("<v:shape"),
        "shading": xml_str.count("<w:shd"),
        "borders": xml_str.count("<w:pBdr"),
        "em_dashes": plain_text.count("\u2014"),
    }


def _resolve_output_path(in_path: Path, output_dir: Optional[str]) -> Path:
    out_name = f"{in_path.stem}_humanized{in_path.suffix}"
    if output_dir:
        out_root = Path(output_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        return out_root / out_name
    return in_path.with_name(out_name)


def rewrite_file(path, req, ctx):
    from docx import Document

    path = Path(path)
    out = (
        Path(req["output_path"])
        if req.get("output_path")
        else _resolve_output_path(path, req.get("output_dir"))
    )
    docx = path.suffix.lower() == ".docx"
    if docx:
        from io import BytesIO

        original_bytes = path.read_bytes()
        doc = Document(BytesIO(original_bytes))
        source = DP.extract_docx_plain_text(doc)
        preset = DP.resolve_format_preset(req.get("format_preset"), req.get("clean_format", True))
        before = DP.prose_only(doc)
        xml_before = _docx_xml_stats(doc, source)
        safe = req.get("assignment_safe", False)
        units, targets, kept, _ = DP.plan_docx(doc, T.Planner(), assignment_safe=safe)
        original_units = {u.id: u.text for u in units}

        def stage(values):
            staged = Document(BytesIO(original_bytes))
            _, dest, _, _ = DP.plan_docx(staged, T.Planner(), assignment_safe=safe)
            changed = {i: entry for i, entry in dest.items()
                       if any(values.get(k, original_units[k]) != original_units[k] for k in entry[1])}
            if changed:
                DP.apply_docx_rewrites(changed, values, format_preset=preset)
            DP.clean_docx_formatting(
                staged, req.get("strip_images", False), preset, req.get("strip_page_breaks", False),
                preserve_text=safe or req.get("rewrite_scope") == "flagged_only",
            )
            return staged

        result, chosen = rewrite(
            req,
            ctx,
            source,
            units,
            lambda v: DP.extract_docx_plain_text(stage(v)),
            body=lambda v: DP.prose_only(stage(v)),
        )
        staged = stage(chosen)
        if DP.extract_docx_plain_text(staged) != result["text"]:
            staged = doc
            DP.clean_docx_formatting(
                staged, req.get("strip_images", False), "preserve", req.get("strip_page_breaks", False)
            )
        after = DP.prose_only(staged)
        result.update(
            prose_text=after,
            blocks=DP.extract_docx_blocks(staged),
            kept=dict(kept),
            xml_before=xml_before,
            xml_after=_docx_xml_stats(staged, result["text"]),
            clean_format=preset != "preserve",
            format_preset=preset,
            strip_images=req.get("strip_images", False),
            strip_page_breaks=req.get("strip_page_breaks", False),
        )
        if result["mesmer_after"]:
            with detector(req, ctx, keys(req)[0]) as (det, _):
                result.update(
                    mesmer_prose_before=det.analyze(before)
                    if before and req.get("score_before", True)
                    else None,
                    mesmer_prose_after=det.analyze(after) if after else None,
                )
    else:
        if path.suffix.lower() not in (".md", ".txt", ".markdown"):
            raise ValueError("Unsupported document type")
        result = action_humanize_text(dict(req, text=path.read_text(encoding="utf-8-sig")), ctx)
        result.update(format_preset="preserve", clean_format=False, strip_images=False)
    emit_progress("saving", 98, "Checking acceptance before publication", ctx)
    saved = None
    if not (req.get("acceptance_policy") == "require_strict" and result["status"] != "ok"):
        saved = DP.save_document(staged, out) if docx else save_text(out, result["text"])
    result.update(
        input=str(path),
        name=path.name,
        output=str(saved) if saved else None,
        output_name=saved.name if saved else None,
    )
    return result


def action_humanize_files(req, gpu_ctx=None):
    started = time.perf_counter()
    files = []
    paths = req.get("paths", [])
    for idx, path in enumerate(paths):
        emit(dict(type="file_start", index=idx, name=Path(path).name, total_files=len(paths)), gpu_ctx)
        try:
            item = rewrite_file(path, req, gpu_ctx)
        except Exception as exc:
            item = dict(input=path, path=path, name=Path(path).name, error=str(exc), status="error")
        files.append(item)
        emit(dict(type="file_done", index=idx, result=item), gpu_ctx)
    if not files:
        raise ValueError("No input files")
    return dict(
        files=files,
        seconds=round(time.perf_counter() - started, 2),
        avg_tps=sum(r.get("avg_tps", 0) for r in files) / len(files),
        detector_device_used=files[-1].get("detector_device_used"),
        detector_model_used=files[-1].get("detector_model_used"),
    )


def action_export_text_docx(req: Dict[str, Any], gpu_ctx: Any = None) -> Dict[str, Any]:
    text = (req.get("text") or "").strip()
    output_path = req.get("output_path")
    if not text:
        raise ValueError("Nothing to export.")
    if not output_path:
        raise ValueError("Missing output_path.")

    import docx as pydocx
    from docx.shared import Pt

    doc = pydocx.Document()
    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(11)

    blocks = re.split(r"\n{2,}", text.replace("\r\n", "\n"))
    for block in blocks:
        blk = block.strip()
        if not blk:
            continue
        m_head = re.match(r"^(#{1,4})\s+(.+)$", blk)
        if m_head:
            level = len(m_head.group(1))
            p = doc.add_paragraph()
            run = p.add_run(m_head.group(2).strip())
            run.bold = True
            run.font.name = "Calibri"
            run.font.size = Pt(14 if level == 1 else (12.5 if level == 2 else 11.5))
            p.paragraph_format.space_before = Pt(8)
            p.paragraph_format.space_after = Pt(4)
        else:
            p = doc.add_paragraph()
            run = p.add_run(blk)
            run.font.name = "Calibri"
            run.font.size = Pt(11)
            p.paragraph_format.space_after = Pt(6)
            p.paragraph_format.line_spacing = 1.15

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out = DP.save_document(doc, out)
    return {"output": str(out), "bytes": out.stat().st_size}


def action_extract_file_text(req: Dict[str, Any], gpu_ctx: Any = None) -> Dict[str, Any]:
    path_str = req.get("path") or ""
    path = Path(path_str)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")
    ext = path.suffix.lower()
    if ext == ".docx":
        import docx as pydocx

        doc = pydocx.Document(str(path))
        text = DP.extract_docx_plain_text(doc)
    else:
        text = path.read_text(encoding="utf-8-sig", errors="replace").lstrip("\ufeff")
    return {"path": str(path), "name": path.name, "text": text}


ACTIONS = {
    "model_registry": lambda req, gpu_ctx=None: models.registry(),
    "sentence_reroll": action_sentence_reroll,
    "batch": action_humanize_files,
    "inspect_files": action_inspect_files,
    "extract_file_text": action_extract_file_text,
    "detect_text": action_detect_text,
    "detect_batch": action_detect_batch,
    "detect_files": action_detect_files,
    "humanize_text": action_humanize_text,
    "humanize_batch": action_humanize_batch,
    "surgical_reroll": action_surgical_reroll,
    "humanize_presentation": action_humanize_presentation,
    "humanize_files": action_humanize_files,
    "export_text_docx": action_export_text_docx,
}


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass

    raw = sys.stdin.read()
    if not raw.strip():
        emit({"type": "error", "message": "No job payload provided on stdin."})
        return 2

    try:
        req = json.loads(raw)
        action = req.get("action")
        if action not in ACTIONS:
            raise ValueError(f"Unknown action: {action}")
        data = ACTIONS[action](req)
        emit({"type": "result", "data": data})
        return 0
    except Exception as exc:
        emit(
            {
                "type": "error",
                "message": str(exc),
                "traceback": traceback.format_exc(),
            }
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
