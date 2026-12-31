#!/usr/bin/env python3
"""Local closed-loop AI humanizer CLI built on jialinyyzz/humanizer + Mesmer 4B INT8."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
BIN_DIR = BASE_DIR / "bin"
MODEL_PATH = BASE_DIR / "model" / "humanizer-12b-Q6_K.gguf"
VENDOR_DIR = BASE_DIR / "vendor"
sys.path.insert(0, os.getenv("STUDIO_BACKEND_DIR", str(BASE_DIR.parent / "Local-AI-Studio" / "backend")))
import model_registry as models
from model_registry import DETECTOR_DIR
from validation import differences, mask, restore
from ranking import candidate_rank

sys.path.insert(0, str(VENDOR_DIR))
from humanizer import hz_text as T  # noqa: E402
from humanizer import promptfmt  # noqa: E402

# Author-calibrated base sampling (keep top_k=0, min_p=0.0, repeat_penalty=1.0 so the
# humanizer's learned non-AI token distribution is never suppressed).
SAMPLING = {
    "temperature": 1.0,
    "top_p": 0.95,
    "top_k": 0,
    "min_p": 0.0,
    "repeat_penalty": 1.0,
}

# Gentle exploration schedule across best_of candidates & reroll passes (kept tightly around
# the author's calibrated temp=1.0, top_p=0.95, top_k=0, min_p=0.0 so rerolls stay diverse
# without drifting into slang/typos).
CANDIDATE_SAMPLING_SCHEDULE = (
    {"temperature": 1.00, "top_p": 0.95, "top_k": 0, "min_p": 0.0, "repeat_penalty": 1.0},
    {"temperature": 1.02, "top_p": 0.95, "top_k": 0, "min_p": 0.0, "repeat_penalty": 1.0},
    {"temperature": 0.98, "top_p": 0.95, "top_k": 0, "min_p": 0.0, "repeat_penalty": 1.0},
    {"temperature": 1.03, "top_p": 0.96, "top_k": 0, "min_p": 0.0, "repeat_penalty": 1.0},
    {"temperature": 0.99, "top_p": 0.94, "top_k": 0, "min_p": 0.0, "repeat_penalty": 1.0},
    {"temperature": 1.01, "top_p": 0.96, "top_k": 0, "min_p": 0.0, "repeat_penalty": 1.0},
)


def sampling_for_candidate(candidate_index: int, reroll_round: int = 0) -> dict:
    idx = (int(candidate_index) + int(reroll_round) * 2) % len(CANDIDATE_SAMPLING_SCHEDULE)
    return dict(CANDIDATE_SAMPLING_SCHEDULE[idx])


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def is_server_healthy(url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def parallel_slots(ctx_size: int) -> int:
    if ctx_size <= 0:
        raise ValueError("ctx_size must be positive")
    return 2 if ctx_size <= 8192 else 1


def launch_llama_server(model_path: Path, port: int, ctx_size: int = 8192) -> subprocess.Popen:
    server_exe = BIN_DIR / "llama-server.exe"
    if not server_exe.exists():
        raise FileNotFoundError(f"llama-server.exe not found at {server_exe}")
    if not model_path.exists():
        raise FileNotFoundError(f"Model GGUF not found at {model_path}")

    env = dict(os.environ)
    env["PATH"] = f"{BIN_DIR};{env.get('PATH', '')}"
    slots = parallel_slots(ctx_size)
    cmd = [
        str(server_exe),
        "--model",
        str(model_path),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "-c",
        str(ctx_size * slots),
        "-np",
        str(slots),
        "-ngl",
        "99",
        "-fa",
        "on",
        "-ctk",
        "q8_0",
        "-ctv",
        "q8_0",
        "--no-webui",
    ]
    log_path = BASE_DIR / "llama_server.log"
    log_fp = log_path.open("w", encoding="utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        cmd, cwd=str(BIN_DIR), env=env, stdout=log_fp, stderr=subprocess.STDOUT, creationflags=flags
    )
    proc._log_fp = log_fp  # type: ignore[attr-defined]
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 90
    while time.time() < deadline:
        if proc.poll() is not None:
            log_fp.flush()
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
            raise RuntimeError(f"llama-server exited early ({proc.returncode}):\n{tail}")
        if is_server_healthy(url, timeout=1.0):
            return proc
        time.sleep(0.35)
    stop_llama_server(proc)
    raise TimeoutError("Timed out waiting for llama-server to become ready.")


def stop_llama_server(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    finally:
        fp = getattr(proc, "_log_fp", None)
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass


def clean_whitespace_artifacts(text: str) -> str:
    return re.sub(r"[ \t]+\n", "\n", text or "").strip()


def complete_piece(
    url: str,
    draft: str,
    seed: int,
    retries: int = 3,
    max_copy: float = 0.5,
    sizer: Optional[T.Sizer] = None,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    clean_punctuation: bool = True,
    sampling_override: Optional[dict] = None,
    options=None,
    budget=None,
    context=None,
) -> Tuple[str, T.Check, dict]:
    """Generate one piece with quote/citation masking, punctuation cleanup, and fact/copy retries."""
    sizer = sizer or T.Sizer()
    approx_toks = max(64, int(T.count_words(draft) * 1.6))
    n_predict = max(256, min(2048, int(approx_toks * 2.5)))

    options = dict(options or {}, preserve_quotes=preserve_quotes, preserve_citations=preserve_citations)
    masked_draft, restore_map = mask(draft, options)
    use_mask = bool(restore_map)
    smaug = options.get("model_id") == models.SMAUG
    level = options.get("reading_level", "default")
    if level not in ("default", "high_school", "college", "professional"):
        raise ValueError("Invalid reading_level")
    instructions = []
    if level != "default":
        instructions.append(f"Use a {level.replace('_', ' ')} reading level.")
    if budget:
        if budget.target:
            instructions.append(f"Aim for {budget.target} words.")
        if budget.low:
            instructions.append(f"Use at least {budget.low} words.")
        if budget.high is not None:
            instructions.append(f"Use at most {budget.high} words.")
    if context:
        instructions.append("Rewrite only the target sentence.")
        if smaug:
            instructions.append(f"Read-only context before: {context[0]}\nAfter: {context[1]}")
    extra = "\n".join(instructions)
    builder, _ = promptfmt.load_for_model(str(BASE_DIR / "model"))
    sampling = dict(sampling_override) if sampling_override else dict(SAMPLING)

    best: Optional[Tuple[str, T.Check, dict]] = None
    mask_failures = 0

    for attempt in range(retries + 1):
        # If masked generation repeatedly drops a sentinel, fall back to unmasked on the final attempt
        # so we never leak a QUOTE1 / CITE1 token into the user's text.
        attempt_masked = use_mask and (
            options.get("strict_preservation", True) or not (attempt == retries and mask_failures >= retries)
        )
        source = masked_draft if attempt_masked else draft
        if smaug:
            messages = [{"role": "system", "content": extra}] if extra else []
            messages.append({"role": "user", "content": models.SMAUG_PROMPT.format(text=source)})
            body = dict(
                messages=messages,
                max_tokens=n_predict,
                seed=seed + attempt * 977,
                temperature=1.0,
                top_p=0.95,
                top_k=64,
                stop=["<end_of_turn>"],
            )
            endpoint = "/v1/chat/completions"
        else:
            body = dict(
                prompt=(extra + "\n\n" if extra else "") + builder(source),
                n_predict=n_predict,
                seed=seed + attempt * 977,
                **sampling,
            )
            endpoint = "/completion"
        req = urllib.request.Request(
            url.rstrip("/") + endpoint,
            json.dumps(body).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=300) as r:
            res = json.load(r)

        raw_out = (res.get("content") or "").strip()
        truncated = bool(res.get("stopped_limit")) or res.get("stop_type") == "limit"

        if smaug:
            choice = res["choices"][0]
            raw_out = choice["message"]["content"].replace("<end_of_turn>", "").strip()
            truncated = choice.get("finish_reason") == "length"

        # Clean AI punctuation BEFORE restoring masked quotes so verbatim quote internals stay untouched
        if clean_punctuation:
            raw_out = T.clean_punctuation_text(raw_out, strip_em_dashes=True, normalize_quotes=False)
        else:
            raw_out = clean_whitespace_artifacts(raw_out)

        if attempt_masked:
            out, leaked = restore(raw_out, restore_map)
            if leaked:
                mask_failures += 1
        else:
            out, leaked = raw_out, []

        chk = T.check(
            draft,
            out,
            truncated=truncated,
            max_copy=max_copy,
            sizer=sizer,
            check_quotes=preserve_quotes,
            check_citations=preserve_citations,
            leaked_placeholders=leaked,
        )
        timings = res.get("timings", {})
        meta = {
            "tps": round(float(timings.get("predicted_per_second", 0.0)), 1),
            "tokens": int(res.get("tokens_predicted", 0)),
            "masked_spans": len(restore_map) if attempt_masked else 0,
        }
        hard = list(differences(draft, out, options)) + (budget.issues(T.count_words(out)) if budget else [])
        hard.extend(x for x in chk.issues if x not in ("copy", "markup", "too_short", "too_long"))
        meta["hard_issues"] = hard
        if best is None or candidate_rank(hard, None, fluency=chk.score()[0]) > candidate_rank(
            best[2]["hard_issues"], None, fluency=best[1].score()[0]
        ):
            best = (out, chk, meta)
        if not hard and not chk.retry and "language" not in chk.issues:
            break

    assert best is not None
    return best


def load_detector(force_cpu: bool = False):
    """Load Mesmer 4B INT8 detector, falling back to CPU when GPU VRAM is tight."""
    import torch

    sys.path.insert(0, str(DETECTOR_DIR))
    from mesmer_detector import Detector

    device = "cpu"
    if not force_cpu and torch.cuda.is_available():
        free_bytes, _ = torch.cuda.mem_get_info()
        if free_bytes >= 5.2 * (1024**3):
            device = "cuda"
    return Detector(
        str(DETECTOR_DIR / "model"), int8=True, kernels="torch", tokens_per_batch=2048, device=device
    )


def run_server_session(server_url: Optional[str], ctx_size: int, model_id=None):
    import studio_worker

    return studio_worker._acquire_server(server_url, ctx_size, model_id=model_id)


def select_best_candidates(
    units,
    unit_candidates,
    det,
    clean_fn=clean_whitespace_artifacts,
    target_human_prob: float = 0.82,
):
    import rewrite_engine as worker

    selected = {}
    pieces = []
    for unit in units:
        pool = [
            worker.evaluate(unit, clean_fn(out), chk, meta, det, {}, None, 0)
            for out, chk, meta in unit_candidates[unit.id]
        ]
        best = worker.choose(unit, pool, target_human_prob)
        selected[unit.id] = best.text
        pieces.append(worker.piece_stats(unit, best, {}))
    return selected, pieces


def _studio(args, docx=False):
    import studio_worker as worker
    from contextlib import redirect_stdout

    options = args.pop("options")
    req = {**args, **options}
    req["mode"] = "humanize_verify" if req["verify"] else "humanize"
    req.setdefault("max_rerolls", 0)
    with redirect_stdout(sys.stderr):
        if docx:
            req.update(paths=[str(req.pop("in_path"))], output_path=str(req.pop("out_path")))
            result = worker.action_humanize_files(req)["files"][0]
            if "error" in result:
                raise RuntimeError(result["error"])
        else:
            result = worker.action_humanize_text(req)
    result["mesmer"] = result["mesmer_after"]
    return result


def humanize_document(
    text: str,
    server_url: Optional[str] = None,
    best_of: int = 2,
    seed: int = 42,
    verify: bool = True,
    retries: int = 3,
    max_copy: float = 0.5,
    ctx_size: int = 4096,
    keep_server: bool = False,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    clean_punctuation: bool = True,
    target_human_prob: float = 0.82,
    **options,
) -> dict:
    return _studio(locals())


def humanize_docx_file(
    in_path: Path,
    out_path: Path,
    server_url: Optional[str] = None,
    best_of: int = 3,
    seed: int = 42,
    verify: bool = True,
    retries: int = 3,
    max_copy: float = 0.5,
    ctx_size: int = 4096,
    keep_server: bool = False,
    clean_format: bool = True,
    format_preset: Optional[str] = None,
    strip_images: bool = False,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    target_human_prob: float = 0.82,
    **options,
) -> dict:
    return _studio(locals(), True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Rewrite AI text or Word .docx locally with Humanizer-12B Q6_K + Mesmer 4B."
    )
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--text", help="Inline text to humanize")
    src.add_argument("--file", help="Input .txt, .md, or .docx file path")
    ap.add_argument("-o", "--output", help="Write output path (defaults to <stem>_humanized.docx for .docx)")
    ap.add_argument(
        "--best-of", type=int, default=2, help="Candidates per section (default: 2; 1 for fast mode)"
    )
    ap.add_argument("--no-verify", action="store_true", help="Skip Mesmer 4B INT8 scoring")
    ap.add_argument(
        "--keep-format", action="store_true", help="For .docx: preserve all existing Word formatting"
    )
    ap.add_argument(
        "--preset",
        choices=["preserve", "strip_ai", "mla", "apa", "clean"],
        default=None,
        help="For .docx: formatting preset (default: strip_ai unless --keep-format)",
    )
    ap.add_argument("--strip-images", action="store_true", help="For .docx: remove embedded drawings/images")
    ap.add_argument("--no-preserve-quotes", action="store_true", help="Disable verbatim direct-quote locking")
    ap.add_argument(
        "--no-preserve-citations", action="store_true", help="Disable parenthetical citation locking"
    )
    ap.add_argument(
        "--no-clean-punct", action="store_true", help="Disable em-dash/punctuation cleanup before scoring"
    )
    ap.add_argument("--seed", type=int, default=42, help="Random seed base (default: 42)")
    ap.add_argument(
        "--server", help="Use an already-running llama-server URL (default: auto or http://127.0.0.1:8080)"
    )
    ap.add_argument("--ctx-size", type=int, default=4096, help="llama-server context length (default: 4096)")
    ap.add_argument("--keep-server", action="store_true", help="Keep auto-launched server alive after run")
    ap.add_argument(
        "--json", action="store_true", help="Output structured JSON including Mesmer score and fact checks"
    )
    ap.add_argument(
        "--check-only",
        action="store_true",
        help="Only run Mesmer 4B INT8 detector on the input text or .docx",
    )
    for key in ("min-words", "max-words", "target-words", "max-rerolls"):
        ap.add_argument("--" + key, type=int, default=0 if key == "max-rerolls" else None)
    ap.add_argument("--word-count-mode", choices=["flexible", "range", "exact"], default="flexible")
    ap.add_argument("--count-scope", choices=["all", "body_only"], default="all")
    ap.add_argument("--locked-term", action="append", dest="locked_terms", default=[])
    ap.add_argument("--strict-preservation", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--strip-page-breaks", action="store_true")
    ap.add_argument("--model-id")
    ap.add_argument("--reading-level", default="default")
    return ap


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    args = build_parser().parse_args()

    options = {
        key: vars(args)[key]
        for key in (
            "min_words",
            "max_words",
            "target_words",
            "max_rerolls",
            "word_count_mode",
            "count_scope",
            "locked_terms",
            "strict_preservation",
            "strip_page_breaks",
            "model_id",
            "reading_level",
        )
    }
    is_docx = bool(args.file and args.file.lower().endswith(".docx"))
    if is_docx:
        in_path = Path(args.file)
        if args.check_only:
            import docx as pydocx
            import docx_processor as DP

            det = load_detector()
            res = det.analyze(DP.extract_docx_plain_text(pydocx.Document(str(in_path))))
            res.pop("sentences", None)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        out_path = (
            Path(args.output)
            if args.output
            else in_path.with_name(f"{in_path.stem}_humanized{in_path.suffix}")
        )
        result = humanize_docx_file(
            in_path,
            out_path,
            server_url=args.server,
            **options,
            best_of=args.best_of,
            seed=args.seed,
            verify=not args.no_verify,
            ctx_size=args.ctx_size,
            keep_server=args.keep_server,
            clean_format=not args.keep_format,
            format_preset=args.preset,
            strip_images=args.strip_images,
            preserve_quotes=not args.no_preserve_quotes,
            preserve_citations=not args.no_preserve_citations,
        )
        if result["issues"] and not args.json:
            print("Review required", result["issues"], file=sys.stderr)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"Output: {result.get('output')} (preset={result.get('format_preset')})")
            if result["mesmer"] and result["mesmer"]["probs"]["human"] is not None:
                m, p = result["mesmer"], result["mesmer"]["probs"]
                print(
                    f"[Mesmer 4B] verdict={m['verdict']} human={p['human']:.3f} ai={p['ai']:.3f} "
                    f"ai_edited={p['ai_edited']:.3f} flagged={m['flagged_fraction']:.3f} ({result['seconds']}s)"
                )
        return 4 if result.get("status") == "review_required" else 0

    if args.text is not None:
        raw_text = args.text
    elif args.file:
        raw_text = Path(args.file).read_text(encoding="utf-8-sig")
    elif not sys.stdin.isatty():
        raw_text = sys.stdin.read()
    else:
        print("Provide --text, --file, or pipe input on stdin.", file=sys.stderr)
        return 2

    raw_text = raw_text.lstrip("\ufeff")
    if not raw_text.strip():
        print("Input text is empty.", file=sys.stderr)
        return 2

    if args.check_only:
        det = load_detector()
        res = det.analyze(raw_text)
        res.pop("sentences", None)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    result = humanize_document(
        raw_text,
        server_url=args.server,
        **options,
        best_of=args.best_of,
        seed=args.seed,
        verify=not args.no_verify,
        ctx_size=args.ctx_size,
        keep_server=args.keep_server,
        preserve_quotes=not args.no_preserve_quotes,
        preserve_citations=not args.no_preserve_citations,
        clean_punctuation=not args.no_clean_punct,
    )

    if args.output:
        from document_io import save_text

        result["output"] = str(save_text(args.output, result["text"]))
        if not args.json:
            print(f"Saved {result['output']}", file=sys.stderr)

    if result["issues"] and not args.json:
        print("Review required", result["issues"], file=sys.stderr)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if not args.output:
            print(result["text"])
        if result["mesmer"] and result["mesmer"]["probs"]["human"] is not None:
            m = result["mesmer"]
            p = m["probs"]
            print(
                f"\n[Mesmer 4B] verdict={m['verdict']} human={p['human']:.3f} ai={p['ai']:.3f} "
                f"ai_edited={p['ai_edited']:.3f} flagged={m['flagged_fraction']:.3f} ({result['seconds']}s)",
                file=sys.stderr,
            )
        for ps in result["pieces"]:
            if (
                ps["missing_numbers"]
                or ps["added_numbers"]
                or ps["missing_urls"]
                or ps.get("missing_quotes")
                or ps.get("missing_citations")
                or ps["issues"]
            ):
                print(
                    f"[check line {ps['line']}] issues={ps['issues']} miss_num={ps['missing_numbers']} "
                    f"miss_quote={len(ps.get('missing_quotes') or [])} miss_cite={ps.get('missing_citations')}",
                    file=sys.stderr,
                )
    return 4 if result.get("status") == "review_required" else 0


if __name__ == "__main__":
    sys.exit(main())
