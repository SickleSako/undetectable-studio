#!/usr/bin/env python3
"""Persistent JSONL subprocess worker for Mesmer 4B / 9B INT8 on CUDA/CPU.

Managed by mcp_bridge/bridge_server.py so:
  - Repeated detect / verify calls run warm on CUDA in ~0.17s (vs 2-40s cold load/CPU).
  - Terminating this child process releases 100% of CUDA VRAM instantaneously (0 MiB leaked)
    whenever Humanizer-12B needs the GPU or the idle timer expires.
"""

from __future__ import annotations

import gc
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from model_registry import DETECTOR_DIR

if str(DETECTOR_DIR) not in sys.path:
    sys.path.insert(0, str(DETECTOR_DIR))


def _resolve_model(model_key: str) -> Tuple[str, Path]:
    key = (model_key or "4b").strip().lower()
    if key == "desklib":
        folder = DETECTOR_DIR / "model-desklib-academic"
        if not (folder / "model.safetensors").exists():
            raise FileNotFoundError("Desklib Academic weights unavailable")
        return key, folder
    if key in ("9b", "mesmer-9b", "mesmer_9b"):
        mdir = DETECTOR_DIR / "model-9b"
        if not (mdir / "int8" / "model.safetensors").exists():
            raise FileNotFoundError(f"Mesmer 9B INT8 weights not found at {mdir}")
        return "9b", mdir
    return "4b", DETECTOR_DIR / "model"


def _query_free_vram_gib() -> float:
    import torch

    torch_free = 0.0
    try:
        if torch.cuda.is_available():
            free_b, _ = torch.cuda.mem_get_info()
            torch_free = free_b / (1024**3)
    except Exception:
        pass

    smi_free: Optional[float] = None
    try:
        flags = 0x08000000 if os.name == "nt" else 0
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            timeout=2,
            text=True,
        )
        smi_free = float(out.strip().splitlines()[0].strip()) / 1024.0
    except Exception:
        pass

    if smi_free is not None and torch_free > 0:
        return min(smi_free, torch_free)
    if smi_free is not None:
        return smi_free
    return torch_free


class PersistentMesmerHost:
    def __init__(self) -> None:
        self.det: Any = None
        self.model_key: Optional[str] = None
        self.device: Optional[str] = None

    def unload(self) -> None:
        if self.det is not None:
            try:
                import torch

                del self.det
                self.det = None
                self.model_key = None
                self.device = None
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                self.det = None
                self.model_key = None
                self.device = None

    def ensure(self, model_key: str = "4b", device_pref: str = "auto") -> Tuple[str, str, float]:
        import torch

        if model_key == "desklib":
            from desklib_detector import Detector
        else:
            from mesmer_detector import Detector

        key, mdir = _resolve_model(model_key)
        pref = (device_pref or "auto").strip().lower()
        threshold = (
            {"4b": 4.4, "9b": 9.0, "desklib": 2.75} if pref == "cuda" else {"4b": 4.8, "9b": 9.6, "desklib": 2.75}
        )
        if self.det is not None and self.model_key == key:
            if pref == self.device or (
                pref != "cpu"
                and (
                    self.device == "cuda"
                    or not torch.cuda.is_available()
                    or _query_free_vram_gib() < threshold[key]
                )
            ):
                return key, self.device or "cpu", 0.0

        t0 = time.perf_counter()
        if self.det is not None:
            self.unload()

        device = "cpu"
        free_gib = 0.0
        if pref != "cpu" and torch.cuda.is_available():
            free_gib = _query_free_vram_gib()
            device = "cuda" if free_gib >= threshold[key] else "cpu"

        tokens_per_batch = 1024 if (key == "9b" and device == "cuda" and free_gib < 12.5) else 2048
        self.det = Detector(
            str(mdir),
            int8=True,
            kernels="torch",
            tokens_per_batch=tokens_per_batch,
            device=device,
        )
        self.model_key = key
        self.device = device
        return key, device, round(time.perf_counter() - t0, 3)

    def handle(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cmd = str(req.get("cmd") or "").strip().lower()
        if cmd == "ping":
            return {
                "ok": True,
                "loaded": self.det is not None,
                "model": self.model_key,
                "device": self.device,
            }
        if cmd == "unload":
            self.unload()
            return {"ok": True, "loaded": False}
        if cmd == "ensure":
            key, dev, load_s = self.ensure(
                model_key=str(req.get("model") or "4b"),
                device_pref=str(req.get("device_pref") or "auto"),
            )
            return {"ok": True, "model": key, "device": dev, "load_seconds": load_s}
        if cmd == "analyze":
            text = req.get("text") or ""
            t0 = time.perf_counter()
            key, dev, load_s = self.ensure(
                model_key=str(req.get("model") or "4b"),
                device_pref=str(req.get("device_pref") or "auto"),
            )
            res = self.det.analyze(text)
            return {
                "ok": True,
                "result": res,
                "model": key,
                "device": dev,
                "load_seconds": load_s,
                "seconds": round(time.perf_counter() - t0, 3),
            }
        if cmd == "analyze_batch":
            texts = req.get("texts") or []
            t0 = time.perf_counter()
            key, dev, load_s = self.ensure(
                model_key=str(req.get("model") or "4b"),
                device_pref=str(req.get("device_pref") or "auto"),
            )
            results = [self.det.analyze(str(t or "")) for t in texts]
            return {
                "ok": True,
                "results": results,
                "model": key,
                "device": dev,
                "load_seconds": load_s,
                "seconds": round(time.perf_counter() - t0, 3),
            }
        if cmd == "quit":
            self.unload()
            return {"ok": True, "quit": True}
        return {"ok": False, "error": f"Unknown command: {cmd}"}


def main() -> int:
    for s in (sys.stdin, sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass

    host = PersistentMesmerHost()
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            req = {}
            try:
                req = json.loads(line)
                resp = host.handle(req)
            except Exception as exc:
                resp = {"ok": False, "error": str(exc), "traceback": traceback.format_exc()}
            if isinstance(req, dict) and "request_id" in req:
                resp["request_id"] = req["request_id"]
            try:
                data = json.dumps(resp, ensure_ascii=False, allow_nan=False)
                sys.stdout.write(data + "\n")
                sys.stdout.flush()
            except OSError as exc:
                if isinstance(exc, BrokenPipeError) or exc.errno in (22, 32):
                    # Avoid a second flush to a broken OS pipe during Python shutdown.
                    if sys.stdout is sys.__stdout__:
                        with open(os.devnull, "w") as sink:
                            os.dup2(sink.fileno(), sys.stdout.fileno())
                    break
                raise
            if resp.get("quit"):
                break
    finally:
        host.unload()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
