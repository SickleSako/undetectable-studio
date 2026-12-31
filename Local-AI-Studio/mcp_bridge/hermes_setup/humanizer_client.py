#!/usr/bin/env python3
"""Zero-token-bloat Python client & CLI for Local AI Studio MCP/REST Bridge (stdlib-only).

Works both inside Hermes `execute_code` (Python stdlib only — no PyYAML/requests needed!)
and as a command-line utility (`humanizer-cli`) on the Ubuntu VM.

Solves two major context/reliability bottlenecks:
  1. Reads/writes .docx files directly on disk so zero base64 ever touches LLM context tokens.
  2. Automatically discovers the bridge URL (http://127.0.0.1:8765) and Bearer token from
     $LOCAL_HUMANIZER_TOKEN, $HERMES_HOME/.env, or ~/.hermes/.env without ever printing secrets.

Examples (CLI):
  humanizer-cli status
  humanizer-cli detect --file essay.txt
  humanizer-cli detect-docx paper.docx
  humanizer-cli humanize --file draft.txt -o final.txt --candidates 2
  humanizer-cli humanize-docx paper.docx -o paper_humanized.docx --preset strip_ai
  humanizer-cli humanize-batch items.json -o out.json
  humanizer-cli surgical-reroll --file essay.txt -o essay_fixed.txt --paragraphs 1,3

Examples (Python inside execute_code):
  import sys; sys.path.insert(0, "~/.hermes/shared")
  import humanizer_client as hc
  res = hc.humanize_docx("draft.docx", "final.docx", format_preset="mla")
  print(hc.format_summary(res))
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_URL = "http://127.0.0.1:8765"


def _read_token_from_env_file(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\s*(?:export\s+)?LOCAL_HUMANIZER_TOKEN\s*=\s*(.+?)\s*$", line)
            if m:
                val = m.group(1).strip().strip("\"'")
                if val and not val.startswith("${"):
                    return val
    except OSError:
        pass
    return ""


def discover_url(url: Optional[str] = None) -> str:
    if url:
        return url.rstrip("/")
    env_url = os.environ.get("LOCAL_HUMANIZER_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    return DEFAULT_URL


def discover_token(token: Optional[str] = None) -> str:
    if token and not token.startswith("${"):
        return token.strip()
    env_tok = os.environ.get("LOCAL_HUMANIZER_TOKEN", "").strip()
    if env_tok and not env_tok.startswith("${"):
        return env_tok

    candidates: List[Path] = []
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    if hermes_home:
        candidates.append(Path(hermes_home) / ".env")
    home = Path.home()
    candidates.append(home / ".hermes" / ".env")
    prof_root = home / ".hermes" / "profiles"
    if prof_root.is_dir():
        for p in sorted(prof_root.iterdir()):
            if p.is_dir():
                candidates.append(p / ".env")

    for p in candidates:
        tok = _read_token_from_env_file(p)
        if tok:
            return tok

    # Windows local fallback: read auth_token from Local-AI-Studio bridge_config.json
    bridge_cfg_candidates = [
        Path(__file__).resolve().parent.parent / "bridge_config.json",
    ]
    for cfg_path in bridge_cfg_candidates:
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
                tok = str(cfg.get("token") or cfg.get("auth_token") or "").strip()
                if tok:
                    return tok
            except Exception:
                pass
    return ""


def discover_agent_name() -> str:
    """Detect which Hermes profile or desktop agent invoked this client for UI queue attribution."""
    explicit = (
        os.environ.get("HERMES_PROFILE")
        or os.environ.get("LOCAL_HUMANIZER_AGENT")
        or os.environ.get("AGENT_NAME")
        or ""
    ).strip()
    if explicit:
        return explicit[:40]

    for candidate in (os.environ.get("HERMES_HOME", ""), os.getcwd()):
        norm = str(candidate or "").replace("\\", "/")
        m = re.search(r"/\.hermes/profiles/([^/]+)", norm)
        if m:
            return m.group(1).strip().title()
        if "/OpenBot/" in norm:
            return "OpenBot"

    return "Windows CLI" if os.name == "nt" else "Hermes CLI"


class BridgeFailure(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def validate_response(res):
    if not isinstance(res, dict) or not res:
        raise BridgeFailure(1, "Invalid bridge response")
    status = res.get("status")
    if res.get("bridge_offline") or res.get("windows_bridge_online") is False:
        raise BridgeFailure(3, "Bridge offline")
    if status == "timeout":
        raise BridgeFailure(5, res.get("error", "Bridge timeout"))
    if (
        status in ("validation_error", "review_required", "insufficient_text", "unavailable")
        or res.get("numbers_preserved") is False
    ):
        raise BridgeFailure(4, str(res.get("issues") or res.get("error") or status))
    if res.get("error") or status in ("error", "cancelled") or res.get("ok") is False:
        raise BridgeFailure(1, str(res.get("error") or status))
    for item in res.get("items") or []:
        validate_response(item)
    return res


def _http_json(*args, **kwargs):
    return validate_response(_request_json(*args, **kwargs))


def _request_json(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    url: Optional[str] = None,
    token: Optional[str] = None,
    timeout: float = 900.0,
) -> Dict[str, Any]:
    base = discover_url(url)
    tok = discover_token(token)
    headers: Dict[str, str] = {
        "Accept": "application/json",
        "X-Agent-Name": discover_agent_name(),
    }
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict) and parsed.get("bridge_offline"):
                return parsed
            msg = parsed.get("error") if isinstance(parsed, dict) else body
        except Exception:
            msg = body
        code = 5 if exc.code in (408, 504) else 4 if exc.code in (400, 422) else 3 if exc.code == 503 else 1
        raise BridgeFailure(code, f"Bridge HTTP {exc.code}: {msg}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise BridgeFailure(5, "Bridge timeout") from exc
        return {
            "bridge_offline": True,
            "windows_bridge_online": False,
            "error": f"Bridge unreachable at {base}: {exc.reason}",
        }


def health(url: Optional[str] = None) -> Dict[str, Any]:
    return _http_json("GET", "/health", url=url, timeout=5.0)


def status(url: Optional[str] = None, token: Optional[str] = None) -> Dict[str, Any]:
    return _http_json("GET", "/api/status", url=url, token=token, timeout=10.0)


def start_studio(
    ctx_size: int = 4096, launch_gui: bool = False, url: Optional[str] = None, token: Optional[str] = None
) -> Dict[str, Any]:
    return _http_json(
        "POST",
        "/api/studio/start",
        {"ctx_size": ctx_size, "launch_gui": launch_gui},
        url=url,
        token=token,
        timeout=120.0,
    )


def stop_studio(
    close_gui: bool = False, url: Optional[str] = None, token: Optional[str] = None
) -> Dict[str, Any]:
    return _http_json(
        "POST", "/api/studio/stop", {"close_gui": close_gui}, url=url, token=token, timeout=30.0
    )


def detect(
    text: str,
    detector: str = "4b",
    include_paragraphs: bool = False,
    url: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    return _http_json(
        "POST",
        "/api/detect",
        {"text": text, "detector_model": detector, "include_paragraphs": include_paragraphs},
        url=url,
        token=token,
        timeout=300.0,
    )


def detect_batch(
    items: List[Dict[str, Any]],
    detector: str = "4b",
    url: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    return _http_json(
        "POST",
        "/api/detect-batch",
        {"items": items, "detector_model": detector},
        url=url,
        token=token,
        timeout=300.0,
    )


def detect_docx(
    path: str | Path,
    detector: str = "4b",
    include_paragraphs: bool = True,
    url: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f".docx file not found: {p}")
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return _http_json(
        "POST",
        "/api/detect-docx",
        {
            "filename": p.name,
            "docx_base64": b64,
            "detector_model": detector,
            "include_paragraphs": include_paragraphs,
        },
        url=url,
        token=token,
        timeout=300.0,
    )


def humanize(
    text: str,
    mode: str = "humanize_verify",
    candidates: int = 2,
    detector: str = "4b",
    score_before: bool = True,
    auto_reroll: bool = True,
    target_human_prob: float = 0.82,
    max_rerolls: int = 2,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    clean_punctuation: bool = True,
    verify_strict: bool = False,
    compact: bool = True,
    url: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    return _http_json(
        "POST",
        "/api/humanize",
        {
            "text": text,
            "mode": mode,
            "candidates": candidates,
            "detector_model": detector,
            "score_before": score_before,
            "auto_reroll": auto_reroll,
            "target_human_prob": target_human_prob,
            "max_rerolls": max_rerolls,
            "preserve_quotes": preserve_quotes,
            "preserve_citations": preserve_citations,
            "clean_punctuation": clean_punctuation,
            "verify_strict": verify_strict,
            "compact": compact,
        },
        url=url,
        token=token,
        timeout=600.0,
    )


def humanize_batch(
    items: List[Dict[str, Any]],
    mode: str = "humanize_verify",
    candidates: int = 2,
    detector: str = "4b",
    score_before: bool = True,
    auto_reroll: bool = True,
    target_human_prob: float = 0.82,
    max_rerolls: int = 2,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    clean_punctuation: bool = True,
    verify_strict: bool = False,
    compact: bool = True,
    url: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    return _http_json(
        "POST",
        "/api/humanize-batch",
        {
            "items": items,
            "mode": mode,
            "candidates": candidates,
            "detector_model": detector,
            "score_before": score_before,
            "auto_reroll": auto_reroll,
            "target_human_prob": target_human_prob,
            "max_rerolls": max_rerolls,
            "preserve_quotes": preserve_quotes,
            "preserve_citations": preserve_citations,
            "clean_punctuation": clean_punctuation,
            "verify_strict": verify_strict,
            "compact": compact,
        },
        url=url,
        token=token,
        timeout=900.0,
    )


def surgical_reroll(
    text: str,
    target_paragraphs: Optional[List[int]] = None,
    target_human_prob: float = 0.82,
    candidates: int = 3,
    max_rerolls: int = 2,
    detector: str = "4b",
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    clean_punctuation: bool = True,
    verify_strict: bool = False,
    compact: bool = True,
    url: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    return _http_json(
        "POST",
        "/api/surgical-reroll",
        {
            "text": text,
            "target_paragraphs": target_paragraphs,
            "target_human_prob": target_human_prob,
            "candidates": candidates,
            "max_rerolls": max_rerolls,
            "detector_model": detector,
            "preserve_quotes": preserve_quotes,
            "preserve_citations": preserve_citations,
            "clean_punctuation": clean_punctuation,
            "verify_strict": verify_strict,
            "compact": compact,
        },
        url=url,
        token=token,
        timeout=600.0,
    )


def humanize_docx(
    in_path: str | Path,
    out_path: Optional[str | Path] = None,
    format_preset: str = "strip_ai",
    strip_images: bool = False,
    verify: bool = True,
    candidates: int = 2,
    detector: str = "4b",
    auto_reroll: bool = True,
    target_human_prob: float = 0.82,
    max_rerolls: int = 2,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    verify_strict: bool = False,
    compact: bool = True,
    url: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """Humanize a .docx file directly on disk and return a compact summary (NO base64 in result!)."""
    src = Path(in_path)
    if not src.is_file():
        raise FileNotFoundError(f".docx file not found: {src}")
    dst = Path(out_path) if out_path else src.with_name(f"{src.stem}_humanized{src.suffix}")

    b64_in = base64.b64encode(src.read_bytes()).decode("ascii")
    res = _http_json(
        "POST",
        "/api/humanize-docx",
        {
            "filename": src.name,
            "docx_base64": b64_in,
            "format_preset": format_preset,
            "clean_format": format_preset != "preserve",
            "strip_images": strip_images,
            "verify": verify,
            "candidates": candidates,
            "detector_model": detector,
            "auto_reroll": auto_reroll,
            "target_human_prob": target_human_prob,
            "max_rerolls": max_rerolls,
            "preserve_quotes": preserve_quotes,
            "preserve_citations": preserve_citations,
            "verify_strict": verify_strict,
            "compact": compact,
        },
        url=url,
        token=token,
        timeout=900.0,
    )
    if res.get("bridge_offline"):
        return res

    out_b64 = res.pop("docx_base64", "")
    if not out_b64:
        raise RuntimeError("Bridge response did not include docx_base64.")
    dst.parent.mkdir(parents=True, exist_ok=True)
    from document_io import atomic_output
    import zipfile

    def verify(path):
        with zipfile.ZipFile(path) as z:
            if z.testzip() or "word/document.xml" not in z.namelist():
                raise ValueError("Invalid DOCX")

    dst = atomic_output(dst, lambda tmp: tmp.write_bytes(base64.b64decode(out_b64, validate=True)), verify)
    res["saved_path"] = str(dst)
    res["bytes_written"] = dst.stat().st_size
    return res


def humanize_presentation(
    items: List[Dict[str, Any]],
    mode: str = "humanize_verify",
    candidates: int = 2,
    detector: str = "4b",
    rewrite_titles: bool = False,
    clean_punctuation: bool = True,
    min_bullet_words: int = 6,
    auto_reroll: bool = True,
    target_human_prob: float = 0.80,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    compact: bool = True,
    url: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    return _http_json(
        "POST",
        "/api/humanize-presentation",
        {
            "items": items,
            "mode": mode,
            "candidates": candidates,
            "detector_model": detector,
            "rewrite_titles": rewrite_titles,
            "clean_punctuation": clean_punctuation,
            "min_bullet_words": min_bullet_words,
            "auto_reroll": auto_reroll,
            "target_human_prob": target_human_prob,
            "preserve_quotes": preserve_quotes,
            "preserve_citations": preserve_citations,
            "compact": compact,
        },
        url=url,
        token=token,
        timeout=900.0,
    )


def format_summary(res: Dict[str, Any]) -> str:
    """Produce a crisp 3-8 line summary suitable for agent stdout without bloating context."""
    if res.get("bridge_offline"):
        return f"OFFLINE: {res.get('error') or res.get('message') or 'Windows GPU bridge offline'}"

    lines: List[str] = []
    if "saved_path" in res:
        lines.append(
            f"Saved: {res['saved_path']} ({res.get('bytes_written', 0)} bytes, preset={res.get('format_preset')})"
        )
    if "before_full" in res or "after_full" in res:
        bf, af = res.get("before_full") or {}, res.get("after_full") or {}
        lines.append(
            f"Full Doc ({res.get('detector_model_used')}/{res.get('detector_device_used')}): "
            f"{bf.get('verdict')} ({bf.get('human_prob')}) -> {af.get('verdict')} ({af.get('human_prob')}) "
            f"in {res.get('seconds')}s"
        )
        ap = res.get("after_prose")
        if ap:
            lines.append(f"Prose Only: {ap.get('verdict')} (human={ap.get('human_prob')})")
    elif "full_document" in res:
        fd = res.get("full_document") or {}
        po = res.get("prose_only") or {}
        lines.append(
            f"Docx Detect ({res.get('detector_model_used')}/{res.get('device_used')}, {res.get('seconds')}s): "
            f"full={fd.get('verdict')} (human={fd.get('human_prob')}) | prose={po.get('verdict')} (human={po.get('human_prob')})"
        )
        for s in (fd.get("flagged_sentences") or fd.get("top_suspect_sentences") or [])[:4]:
            lines.append(
                f"  [p{s.get('paragraph_index', '?')} {s.get('label')} h={s.get('human_prob')}] {s.get('text', '')[:110]}"
            )
    elif "before" in res and "after" in res:
        b, a = res.get("before") or {}, res.get("after") or {}
        lines.append(
            f"Humanize ({res.get('detector_model_used')}/{res.get('detector_device_used')}, {res.get('seconds')}s): "
            f"{b.get('verdict')} ({b.get('human_prob')}) -> {a.get('verdict')} ({a.get('human_prob')}) "
            f"| rerolls={res.get('rerolled_chunks', 0)} (improved={res.get('rerolled_improved', 0)})"
        )
        if "targeted_paragraphs" in res:
            lines.append(
                f"Surgical paragraphs: targeted={res.get('targeted_paragraphs')} modified={res.get('modified_paragraphs')}"
            )
        for s in (a.get("flagged_sentences") or a.get("top_suspect_sentences") or [])[:3]:
            lines.append(
                f"  [p{s.get('paragraph_index', '?')} {s.get('label')} h={s.get('human_prob')}] {s.get('text', '')[:110]}"
            )
    elif "result" in res and isinstance(res["result"], dict):
        r = res["result"]
        lines.append(
            f"Detect ({res.get('detector_model_used')}/{res.get('device_used')}, {res.get('seconds')}s): "
            f"verdict={r.get('verdict')} human={r.get('human_prob')} ai={r.get('ai_prob')} ai_edited={r.get('ai_edited_prob')} "
            f"flagged={r.get('flagged_sentences_total', len(r.get('flagged_sentences') or []))}"
        )
        for s in (r.get("flagged_sentences") or r.get("top_suspect_sentences") or [])[:4]:
            lines.append(
                f"  [p{s.get('paragraph_index', '?')} {s.get('label')} h={s.get('human_prob')}] {s.get('text', '')[:110]}"
            )
    elif "items" in res and "summary" in res:
        sm = res["summary"]
        lines.append(
            f"Batch ({res.get('detector_model_used')}/{res.get('detector_device_used')}, {res.get('seconds')}s): "
            f"items={sm.get('total_items')} passed={sm.get('passed_target_count', '?')} "
            f"nums={sm.get('all_numbers_preserved')} quotes={sm.get('all_quotes_preserved')} cites={sm.get('all_citations_preserved')}"
        )
        for it in res["items"][:8]:
            af = it.get("after") or {}
            lines.append(f"  [{it.get('id')}] {af.get('verdict')} human={af.get('human_prob')}")
    elif "service" in res:
        gpu = res.get("gpu") or {}
        idle_rem = res.get("idle_seconds_remaining")
        idle_str = f"{idle_rem}s" if idle_rem is not None else "idle"
        lines.append(
            f"Bridge v{res.get('version', '?')} ONLINE | resident={res.get('resident_gpu_model')} "
            f"| busy={res.get('busy')} queue={res.get('queue_depth', 0)} "
            f"| VRAM free={gpu.get('vram_free_mib', '?')}/{gpu.get('vram_total_mib', '?')} MiB "
            f"| idle_unload={idle_str}"
        )

    if "numbers_preserved" in res:
        lines.append(
            f"Guards: numbers={res.get('numbers_preserved')} urls={res.get('urls_preserved')} "
            f"quotes={res.get('quotes_preserved')} citations={res.get('citations_preserved')}"
        )
    if res.get("after_strict_9b") or res.get("after_full_strict_9b"):
        s9 = res.get("after_strict_9b") or res.get("after_full_strict_9b") or {}
        lines.append(f"Strict 9B Gate: verdict={s9.get('verdict')} human={s9.get('human_prob')}")
    return "\n".join(lines) if lines else json.dumps(res, ensure_ascii=False)


def _read_text_arg(args: argparse.Namespace) -> str:
    if getattr(args, "text", None) is not None:
        return args.text
    if getattr(args, "file", None):
        return Path(args.file).read_text(encoding="utf-8-sig")
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise SystemExit("Provide --text, --file, or pipe input on stdin.")


def main():
    try:
        return _main()
    except BridgeFailure as exc:
        print(str(exc), file=sys.stderr)
        return exc.code
    except TimeoutError as exc:
        print(str(exc), file=sys.stderr)
        return 5
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _main() -> int:
    ap = argparse.ArgumentParser(description="Zero-token-bloat CLI for Local AI Studio Bridge")
    ap.add_argument("--url", default=None, help="Bridge base URL (default: http://127.0.0.1:8765)")
    ap.add_argument("--token", default=None, help="Bearer token (auto-discovered from ~/.hermes/.env)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Show bridge & GPU status")
    p_st.add_argument("--json", action="store_true")

    sub.add_parser("start", help="Optional manual warm-up of Humanizer-12B")
    sub.add_parser("stop", help="Unload GPU models immediately")

    p_det = sub.add_parser("detect", help="Detect AI probability of text or file")
    p_det.add_argument("--file", default=None)
    p_det.add_argument("--text", default=None)
    p_det.add_argument("--detector", choices=["4b", "9b", "desklib"], default="4b")
    p_det.add_argument("--paragraphs", action="store_true")
    p_det.add_argument("--json", action="store_true")

    p_dd = sub.add_parser("detect-docx", help="Detect AI probability of a .docx file on disk")
    p_dd.add_argument("docx", type=Path)
    p_dd.add_argument("--detector", choices=["4b", "9b", "desklib"], default="4b")
    p_dd.add_argument("--json", action="store_true")

    p_db = sub.add_parser("detect-batch", help="Detect multiple {id, text} items from JSON file")
    p_db.add_argument("items_json", type=Path)
    p_db.add_argument("--detector", choices=["4b", "9b", "desklib"], default="4b")
    p_db.add_argument("--json", action="store_true")

    p_hum = sub.add_parser("humanize", help="Humanize text or .txt/.md file")
    p_hum.add_argument("--file", default=None)
    p_hum.add_argument("--text", default=None)
    p_hum.add_argument("-o", "--output", type=Path, default=None)
    p_hum.add_argument("--mode", choices=["humanize_verify", "humanize_fast"], default="humanize_verify")
    p_hum.add_argument("--candidates", type=int, default=2)
    p_hum.add_argument("--detector", choices=["4b", "9b", "desklib"], default="4b")
    p_hum.add_argument("--target", type=float, default=0.82)
    p_hum.add_argument("--max-rerolls", type=int, default=2)
    p_hum.add_argument("--strict-9b", action="store_true")
    p_hum.add_argument("--no-preserve-quotes", action="store_true")
    p_hum.add_argument("--no-preserve-citations", action="store_true")
    p_hum.add_argument("--json", action="store_true")

    p_hd = sub.add_parser(
        "humanize-docx", help="Humanize a .docx file directly on disk (zero base64 in context)"
    )
    p_hd.add_argument("docx", type=Path)
    p_hd.add_argument("-o", "--output", type=Path, default=None)
    p_hd.add_argument("--preset", choices=["preserve", "strip_ai", "mla", "apa", "clean"], default="strip_ai")
    p_hd.add_argument("--strip-images", action="store_true")
    p_hd.add_argument("--candidates", type=int, default=2)
    p_hd.add_argument("--detector", choices=["4b", "9b", "desklib"], default="4b")
    p_hd.add_argument("--target", type=float, default=0.82)
    p_hd.add_argument("--max-rerolls", type=int, default=2)
    p_hd.add_argument("--strict-9b", action="store_true")
    p_hd.add_argument("--no-verify", action="store_true")
    p_hd.add_argument("--json", action="store_true")

    p_hb = sub.add_parser("humanize-batch", help="Humanize multiple {id, text} items from JSON file")
    p_hb.add_argument("items_json", type=Path)
    p_hb.add_argument("-o", "--output", type=Path, default=None)
    p_hb.add_argument("--candidates", type=int, default=2)
    p_hb.add_argument("--detector", choices=["4b", "9b", "desklib"], default="4b")
    p_hb.add_argument("--target", type=float, default=0.82)
    p_hb.add_argument("--max-rerolls", type=int, default=2)
    p_hb.add_argument("--strict-9b", action="store_true")
    p_hb.add_argument("--json", action="store_true")

    p_sr = sub.add_parser("surgical-reroll", help="Re-humanize only specific or worst paragraphs")
    p_sr.add_argument("--file", default=None)
    p_sr.add_argument("--text", default=None)
    p_sr.add_argument("-o", "--output", type=Path, default=None)
    p_sr.add_argument(
        "--paragraphs", default=None, help="Comma-separated 0-based paragraph indices (auto if omitted)"
    )
    p_sr.add_argument("--candidates", type=int, default=3)
    p_sr.add_argument("--target", type=float, default=0.82)
    p_sr.add_argument("--max-rerolls", type=int, default=2)
    p_sr.add_argument("--detector", choices=["4b", "9b", "desklib"], default="4b")
    p_sr.add_argument("--strict-9b", action="store_true")
    p_sr.add_argument("--json", action="store_true")

    args = ap.parse_args()

    if args.cmd == "status":
        res = status(url=args.url, token=args.token)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else format_summary(res))
        return 0 if not res.get("bridge_offline") else 3

    if args.cmd == "start":
        res = start_studio(url=args.url, token=args.token)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "stop":
        res = stop_studio(url=args.url, token=args.token)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "detect":
        res = detect(
            _read_text_arg(args),
            detector=args.detector,
            include_paragraphs=args.paragraphs,
            url=args.url,
            token=args.token,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else format_summary(res))
        return 0

    if args.cmd == "detect-docx":
        res = detect_docx(args.docx, detector=args.detector, url=args.url, token=args.token)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else format_summary(res))
        return 0

    if args.cmd == "detect-batch":
        raw = json.loads(args.items_json.read_text(encoding="utf-8-sig"))
        items = raw.get("items") if isinstance(raw, dict) else raw
        res = detect_batch(items, detector=args.detector, url=args.url, token=args.token)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else format_summary(res))
        return 0

    if args.cmd == "humanize":
        res = humanize(
            _read_text_arg(args),
            mode=args.mode,
            candidates=args.candidates,
            detector=args.detector,
            target_human_prob=args.target,
            max_rerolls=args.max_rerolls,
            preserve_quotes=not args.no_preserve_quotes,
            preserve_citations=not args.no_preserve_citations,
            verify_strict=args.strict_9b,
            url=args.url,
            token=args.token,
        )
        if args.output and res.get("humanized_text"):
            args.output.parent.mkdir(parents=True, exist_ok=True)
            from document_io import save_text

            res["saved_path"] = str(save_text(args.output, res["humanized_text"]))
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            if not args.output and res.get("humanized_text"):
                print(res["humanized_text"])
                print("---")
            print(format_summary(res))
        return 0

    if args.cmd == "humanize-docx":
        res = humanize_docx(
            args.docx,
            out_path=args.output,
            format_preset=args.preset,
            strip_images=args.strip_images,
            verify=not args.no_verify,
            candidates=args.candidates,
            detector=args.detector,
            target_human_prob=args.target,
            max_rerolls=args.max_rerolls,
            verify_strict=args.strict_9b,
            url=args.url,
            token=args.token,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else format_summary(res))
        return 0

    if args.cmd == "humanize-batch":
        raw = json.loads(args.items_json.read_text(encoding="utf-8-sig"))
        items = raw.get("items") if isinstance(raw, dict) else raw
        res = humanize_batch(
            items,
            candidates=args.candidates,
            detector=args.detector,
            target_human_prob=args.target,
            max_rerolls=args.max_rerolls,
            verify_strict=args.strict_9b,
            url=args.url,
            token=args.token,
        )
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            from document_io import save_text

            res["saved_path"] = str(
                save_text(args.output, json.dumps(res, ensure_ascii=False, indent=2) + "\n")
            )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else format_summary(res))
        return 0

    if args.cmd == "surgical-reroll":
        paras = [int(x.strip()) for x in args.paragraphs.split(",") if x.strip()] if args.paragraphs else None
        res = surgical_reroll(
            _read_text_arg(args),
            target_paragraphs=paras,
            target_human_prob=args.target,
            candidates=args.candidates,
            max_rerolls=args.max_rerolls,
            detector=args.detector,
            verify_strict=args.strict_9b,
            url=args.url,
            token=args.token,
        )
        if args.output and res.get("humanized_text"):
            args.output.parent.mkdir(parents=True, exist_ok=True)
            from document_io import save_text

            res["saved_path"] = str(save_text(args.output, res["humanized_text"]))
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            if not args.output and res.get("humanized_text"):
                print(res["humanized_text"])
                print("---")
            print(format_summary(res))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
