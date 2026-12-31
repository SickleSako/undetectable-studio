#!/usr/bin/env python3
"""Lightweight PowerPoint (.pptx) text-only bridge for Local AI Studio.

Runs on your Ubuntu VM (e.g. alongside Hermes Agent). Instead of uploading a large
.pptx binary over Tailscale, it extracts ONLY the slide text slots (titles, bullets,
body text boxes, table prose, and speaker notes) into a tiny ID-mapped JSON payload,
sends that JSON to your Windows PC's /api/humanize-presentation endpoint, and patches
only the rewritten strings back into the original .pptx while preserving 100% of
themes, fonts, colors, layouts, charts, and embedded images.

Requires: pip install python-pptx   (HTTP uses Python stdlib only)

Examples:
  # One-shot end-to-end (sends ONLY text JSON over Tailscale):
  export LOCAL_HUMANIZER_TOKEN="your_token"
  python3 pptx_text_bridge.py humanize deck.pptx -o deck_humanized.pptx

  # Two-step (for Hermes MCP workflows using mcp_local_humanizer_humanize_presentation):
  python3 pptx_text_bridge.py extract deck.pptx -o slides.json
  # ... Hermes calls mcp_local_humanizer_humanize_presentation(items=...) and saves result.json ...
  python3 pptx_text_bridge.py apply deck.pptx result.json -o deck_humanized.pptx
"""

from __future__ import annotations

from document_io import save_text
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple


DEFAULT_BRIDGE_URL = os.environ.get("LOCAL_HUMANIZER_URL", "http://127.0.0.1:8765")


def _auto_discover_token(explicit: str = "") -> str:
    if explicit and not explicit.startswith("${"):
        return explicit.strip()
    env_tok = os.environ.get("LOCAL_HUMANIZER_TOKEN", "").strip()
    if env_tok and not env_tok.startswith("${"):
        return env_tok
    import re

    for p in (Path.home() / ".hermes" / ".env",):
        if p.is_file():
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r"^\s*(?:export\s+)?LOCAL_HUMANIZER_TOKEN\s*=\s*(.+?)\s*$", line)
                if m:
                    return m.group(1).strip().strip("\"'")
    return ""


def _classify_shape_paragraph(shape: Any, slide: Any, para_idx: int, total_paras: int, p: Any) -> str:
    """Classify a PowerPoint paragraph as title, bullet, or body."""
    try:
        if getattr(slide.shapes, "title", None) is shape:
            return "title"
    except Exception:
        pass

    try:
        if getattr(shape, "is_placeholder", False):
            ph_type = str(shape.placeholder_format.type).upper()
            if "TITLE" in ph_type or "SUBTITLE" in ph_type:
                return "title"
    except Exception:
        pass

    # Detect explicit PowerPoint bullet XML or multi-paragraph list shapes
    try:
        ppr = p._p.pPr
        if ppr is not None:
            xml = ppr.xml
            if "buNone" not in xml and ("buChar" in xml or "buAutoNum" in xml or "buBlip" in xml):
                return "bullet"
    except Exception:
        pass

    if getattr(p, "level", 0) > 0:
        return "bullet"

    # In a multi-paragraph body text box with relatively concise items, treat as bullet
    words = len((p.text or "").split())
    if total_paras >= 2 and words <= 45:
        return "bullet"
    return "body"


def _iter_shapes_recursive(shapes: Iterable[Any], prefix: str = "") -> Iterable[Tuple[str, Any]]:
    for idx, sh in enumerate(shapes):
        key = f"{prefix}sh{idx}" if not prefix else f"{prefix}_sh{idx}"
        if getattr(sh, "shape_type", None) == 6 and hasattr(sh, "shapes"):  # GROUP
            yield from _iter_shapes_recursive(sh.shapes, prefix=key)
        else:
            yield key, sh


def _patch_paragraph_preserve_style(paragraph: Any, new_text: str) -> None:
    from document_io import replace_runs

    runs = list(paragraph.runs)
    if runs:
        replace_runs(runs, new_text)
    else:
        paragraph.text = new_text


def extract_pptx_items(pptx_path: Path) -> List[Dict[str, Any]]:
    from pptx import Presentation

    prs = Presentation(str(pptx_path))
    items: List[Dict[str, Any]] = []

    for s_idx, slide in enumerate(prs.slides, start=1):
        for sh_key, shape in _iter_shapes_recursive(slide.shapes):
            if getattr(shape, "has_text_frame", False):
                paras = list(shape.text_frame.paragraphs)
                total_nonempty = sum(1 for p in paras if (p.text or "").strip())
                for p_idx, p in enumerate(paras):
                    txt = (p.text or "").strip()
                    if not txt:
                        continue
                    kind = _classify_shape_paragraph(shape, slide, p_idx, total_nonempty, p)
                    items.append(
                        {
                            "id": f"s{s_idx}_{sh_key}_p{p_idx}",
                            "kind": kind,
                            "text": txt,
                        }
                    )
            if getattr(shape, "has_table", False):
                table = shape.table
                for r_idx, row in enumerate(table.rows):
                    for c_idx, cell in enumerate(row.cells):
                        for p_idx, p in enumerate(cell.text_frame.paragraphs):
                            txt = (p.text or "").strip()
                            if not txt:
                                continue
                            items.append(
                                {
                                    "id": f"s{s_idx}_{sh_key}_t{r_idx}x{c_idx}_p{p_idx}",
                                    "kind": "body",
                                    "text": txt,
                                }
                            )

        # Speaker notes (usually the highest-signal text for AI detection)
        if (
            getattr(slide, "has_notes_slide", False)
            and slide.notes_slide
            and slide.notes_slide.notes_text_frame
        ):
            for p_idx, p in enumerate(slide.notes_slide.notes_text_frame.paragraphs):
                txt = (p.text or "").strip()
                if not txt:
                    continue
                items.append(
                    {
                        "id": f"s{s_idx}_notes_p{p_idx}",
                        "kind": "notes",
                        "text": txt,
                    }
                )

    return items


def apply_pptx_map(pptx_path: Path, text_map: Dict[str, str], out_path: Path, saved_paths=None) -> int:
    from pptx import Presentation

    prs = Presentation(str(pptx_path))
    updated = 0

    for s_idx, slide in enumerate(prs.slides, start=1):
        for sh_key, shape in _iter_shapes_recursive(slide.shapes):
            if getattr(shape, "has_text_frame", False):
                for p_idx, p in enumerate(shape.text_frame.paragraphs):
                    item_id = f"s{s_idx}_{sh_key}_p{p_idx}"
                    if item_id in text_map and text_map[item_id] != (p.text or "").strip():
                        _patch_paragraph_preserve_style(p, text_map[item_id])
                        updated += 1
            if getattr(shape, "has_table", False):
                table = shape.table
                for r_idx, row in enumerate(table.rows):
                    for c_idx, cell in enumerate(row.cells):
                        for p_idx, p in enumerate(cell.text_frame.paragraphs):
                            item_id = f"s{s_idx}_{sh_key}_t{r_idx}x{c_idx}_p{p_idx}"
                            if item_id in text_map and text_map[item_id] != (p.text or "").strip():
                                _patch_paragraph_preserve_style(p, text_map[item_id])
                                updated += 1

        if (
            getattr(slide, "has_notes_slide", False)
            and slide.notes_slide
            and slide.notes_slide.notes_text_frame
        ):
            for p_idx, p in enumerate(slide.notes_slide.notes_text_frame.paragraphs):
                item_id = f"s{s_idx}_notes_p{p_idx}"
                if item_id in text_map and text_map[item_id] != (p.text or "").strip():
                    _patch_paragraph_preserve_style(p, text_map[item_id])
                    updated += 1

    out_path.parent.mkdir(parents=True, exist_ok=True)
    from document_io import atomic_output

    saved = atomic_output(out_path, lambda tmp: prs.save(str(tmp)), Presentation)
    if saved_paths is not None:
        saved_paths.append(saved)
    return updated


def call_remote_presentation_api(
    bridge_url: str,
    token: str,
    items: List[Dict[str, Any]],
    mode: str = "humanize_verify",
    candidates: int = 2,
    detector_model: str = "4b",
    rewrite_titles: bool = False,
    min_bullet_words: int = 6,
) -> Dict[str, Any]:
    endpoint = bridge_url.rstrip("/") + "/api/humanize-presentation"
    payload = {
        "items": items,
        "mode": mode,
        "candidates": candidates,
        "detector_model": detector_model,
        "rewrite_titles": rewrite_titles,
        "min_bullet_words": min_bullet_words,
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=900) as resp:
            from humanizer_client import validate_response

            return validate_response(json.loads(resp.read().decode("utf-8")))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Bridge HTTP {exc.code}: {body}") from exc


def _load_text_map(json_path: Path) -> Dict[str, str]:
    data = json.loads(json_path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("text_map"), dict):
        return {str(k): str(v) for k, v in data["text_map"].items()}
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        out: Dict[str, str] = {}
        for it in data["items"]:
            if isinstance(it, dict) and "id" in it:
                out[str(it["id"])] = str(it.get("humanized_text", it.get("text", "")))
        return out
    if isinstance(data, dict):
        return {str(k): str(v) for k, v in data.items()}
    raise ValueError("JSON must contain 'text_map', 'items', or a flat {id: text} mapping.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract, remotely humanize (text-only JSON), and apply rewrites back into a .pptx."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ext = sub.add_parser("extract", help="Extract slide text slots to JSON")
    p_ext.add_argument("pptx", type=Path, help="Input .pptx file")
    p_ext.add_argument("-o", "--output", type=Path, default=None, help="Output JSON path (stdout if omitted)")

    p_app = sub.add_parser("apply", help="Patch humanized JSON back into a .pptx")
    p_app.add_argument("pptx", type=Path, help="Original .pptx file")
    p_app.add_argument("json_file", type=Path, help="JSON returned by humanize_presentation")
    p_app.add_argument("-o", "--output", type=Path, required=True, help="Output humanized .pptx path")

    p_hum = sub.add_parser("humanize", help="Extract text -> send JSON to Windows GPU -> patch .pptx locally")
    p_hum.add_argument("pptx", type=Path, help="Input .pptx file")
    p_hum.add_argument(
        "-o", "--output", type=Path, default=None, help="Output .pptx path (default: <stem>_humanized.pptx)"
    )
    p_hum.add_argument(
        "--url", default=DEFAULT_BRIDGE_URL, help=f"Bridge base URL (default: {DEFAULT_BRIDGE_URL})"
    )
    p_hum.add_argument(
        "--token",
        default=os.environ.get("LOCAL_HUMANIZER_TOKEN", ""),
        help="Bearer token (or $LOCAL_HUMANIZER_TOKEN)",
    )
    p_hum.add_argument("--mode", choices=["humanize_verify", "humanize_fast"], default="humanize_verify")
    p_hum.add_argument("--candidates", type=int, default=2)
    p_hum.add_argument("--detector", choices=["4b", "9b"], default="4b")
    p_hum.add_argument("--rewrite-titles", action="store_true", help="Also rewrite slide titles/subtitles")
    p_hum.add_argument("--min-bullet-words", type=int, default=6)
    p_hum.add_argument(
        "--save-report", type=Path, default=None, help="Optional path to save full JSON response"
    )

    args = parser.parse_args()

    if args.cmd == "extract":
        items = extract_pptx_items(args.pptx)
        payload = json.dumps({"items": items}, ensure_ascii=False, indent=2)
        if args.output:
            args.output = save_text(args.output, payload + "\n")
            print(f"Extracted {len(items)} text slots -> {args.output}")
        else:
            print(payload)
        return 0

    if args.cmd == "apply":
        tmap = _load_text_map(args.json_file)
        saved = []
        changed = apply_pptx_map(args.pptx, tmap, args.output, saved)
        args.output = saved[0]
        print(f"Patched {changed} text slot(s) -> {args.output}")
        return 0

    if args.cmd == "humanize":
        tok = _auto_discover_token(args.token)
        if not tok:
            print("Error: Provide --token or set LOCAL_HUMANIZER_TOKEN (or ~/.hermes/.env).", file=sys.stderr)
            return 2
        items = extract_pptx_items(args.pptx)
        if not items:
            print("No text slots found in presentation.", file=sys.stderr)
            return 1
        print(
            f"Extracted {len(items)} text slots from {args.pptx.name} ({len(json.dumps(items))} bytes JSON)..."
        )
        res = call_remote_presentation_api(
            bridge_url=args.url,
            token=tok,
            items=items,
            mode=args.mode,
            candidates=args.candidates,
            detector_model=args.detector,
            rewrite_titles=args.rewrite_titles,
            min_bullet_words=args.min_bullet_words,
        )
        if args.save_report:
            args.save_report = save_text(
                args.save_report, json.dumps(res, ensure_ascii=False, indent=2) + "\n"
            )
        out_path = args.output or args.pptx.with_name(f"{args.pptx.stem}_humanized{args.pptx.suffix}")
        saved = []
        changed = apply_pptx_map(args.pptx, res.get("text_map") or {}, out_path, saved)
        out_path = saved[0]
        summary = res.get("summary") or {}
        print(
            f"Saved: {out_path} ({changed} slot(s) updated, {summary.get('skipped_count', 0)} kept as-is, {res.get('seconds', 0)}s)"
        )
        if res.get("before") and res.get("after"):
            b, a = res["before"], res["after"]
            print(
                f"Deck Mesmer ({res.get('detector_model_used')}): "
                f"Before={b.get('verdict')} (human={b.get('human_prob')}) -> "
                f"After={a.get('verdict')} (human={a.get('human_prob')})"
            )
        if not summary.get("all_numbers_preserved", True):
            print(
                f"WARNING: {summary.get('missing_numbers_count')} number(s) differed — inspect report.",
                file=sys.stderr,
            )
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
