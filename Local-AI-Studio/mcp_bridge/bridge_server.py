"""Local AI Studio — Tailscale MCP (Streamable HTTP) + REST Bridge (v2.0).

Exposes the PC's local Humanizer-12B Q6_K and Mesmer 4B / 9B INT8 detector
to remote agents (such as Hermes Agent running inside a Hyper-V Ubuntu VM)
with:
  - Smart GPU time-slicing between managed llama-server (:8080) and a persistent
    warm Mesmer CUDA subprocess worker (~0.17s warm detections, 0 MiB VRAM leaks)
  - Auto-start on demand + automatic idle VRAM unload (default 8 minutes)
  - FIFO GPU queue with queue_depth & resident_gpu_model telemetry
  - Verbatim direct-quote & academic citation locking + punctuation cleanup before scoring
  - Closed-loop multi-round auto-reroll (chunk + whole-doc fallback) + optional strict 9B gate
  - Compact payloads by default + top_suspect_sentences & worst_paragraphs diagnostics
  - Batch humanize/detect and surgical paragraph reroll endpoints

Endpoints:
  - MCP (Streamable HTTP):   http://<host>:<port>/mcp
  - Health (no auth):        GET  /health
  - Status (Bearer auth):    GET  /api/status
  - Humanize text (auth):    POST /api/humanize
  - Humanize batch (auth):   POST /api/humanize-batch
  - Surgical reroll (auth):  POST /api/surgical-reroll
  - Humanize slides (auth):  POST /api/humanize-presentation
  - Detect text (auth):      POST /api/detect
  - Detect batch (auth):     POST /api/detect-batch
  - Humanize .docx (auth):   POST /api/humanize-docx
  - Detect .docx (auth):     POST /api/detect-docx
  - Studio start/stop:       POST /api/studio/start | /api/studio/stop
"""

from __future__ import annotations

import argparse
import queue
import uuid
import job_protocol as protocol
from owned_process import OwnedProcess
from job_protocol import EXECUTOR

_INSTANCE = uuid.uuid4().hex
_CACHE = {}
import asyncio
import atexit
import base64
import collections
import contextvars
import hmac
import itertools
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

BRIDGE_DIR = Path(__file__).resolve().parent
STUDIO_DIR = BRIDGE_DIR.parent
BACKEND_DIR = STUDIO_DIR / "backend"
WORKSPACE_ROOT = STUDIO_DIR.parent
WORKER_SCRIPT = BACKEND_DIR / "studio_worker.py"
MESMER_WORKER_SCRIPT = BACKEND_DIR / "mesmer_worker.py"
MESMER_STDERR_LOG = BRIDGE_DIR / "mesmer_worker.stderr.log"
STUDIO_EXE = STUDIO_DIR / "Local AI Studio.exe"
HUMANIZER_DIR = WORKSPACE_ROOT / "Local-AI-Humanizer"
LLAMA_SERVER_EXE = HUMANIZER_DIR / "bin" / "llama-server.exe"
LLAMA_SERVER_LOG = HUMANIZER_DIR / "llama_server.log"
PYTHON_EXE = WORKSPACE_ROOT / "Local-AI-Detector" / ".venv" / "Scripts" / "python.exe"
HUMANIZER_MODEL = HUMANIZER_DIR / "model" / "humanizer-12b-Q6_K.gguf"
DETECTOR_4B_DIR = WORKSPACE_ROOT / "Local-AI-Detector" / "model"
DETECTOR_9B_DIR = WORKSPACE_ROOT / "Local-AI-Detector" / "model-9b"
CONFIG_PATH = BRIDGE_DIR / "bridge_config.json"

for _p in (str(BACKEND_DIR), str(HUMANIZER_DIR), str(HUMANIZER_DIR / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import studio_worker as SW  # noqa: E402
import docx_processor as DP  # noqa: E402

BRIDGE_VERSION = "2.1.0"
DEFAULT_PORT = 8765
DEFAULT_VM_TUNNEL_REMOTE_PORT = 18765
DEFAULT_IDLE_UNLOAD_SECONDS = 480
WARM_SERVER_PORT = 8080
MAX_BODY_BYTES = 25 * 1024 * 1024  # 25 MB

# Serialize GPU jobs in clean FIFO order so multi-agent requests queue gracefully instead of OOMing
GPU_LOCK = asyncio.Lock()
_ASYNC_JOB = contextvars.ContextVar("async_job", default=None)
QUEUE_WAITING = 0
_TELEMETRY_LOCK = threading.Lock()
_JOB_SEQ = itertools.count(1)
ACTIVE_JOB: Dict[str, Any] = {
    "running": False,
    "id": None,
    "action": None,
    "label": None,
    "source": None,
    "transport": None,
    "detector_model": None,
    "candidates": None,
    "queued_at": None,
    "started_at": None,
    "wait_s": 0.0,
    "stage": None,
    "percent": 0.0,
    "detail": None,
    "tok_per_s": None,
}
QUEUED_JOBS: List[Dict[str, Any]] = []
RECENT_JOBS: collections.deque = collections.deque(maxlen=30)
_REQUEST_CTX: contextvars.ContextVar[Optional[Dict[str, str]]] = contextvars.ContextVar(
    "bridge_request_ctx", default=None
)
_TUNNEL_STOP = threading.Event()
_TUNNEL_PROC: Dict[str, Any] = {"proc": None}


def detect_tailscale_ip() -> Optional[str]:
    """Return this machine's Tailscale IPv4 address if available."""
    candidates = [
        shutil.which("tailscale"),
        r"C:\Program Files\Tailscale\tailscale.exe",
    ]
    for exe in candidates:
        if not exe or not Path(exe).exists():
            continue
        try:
            kwargs: Dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            out = subprocess.check_output(
                [exe, "ip", "-4"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
                **kwargs,
            ).strip()
            first = out.splitlines()[0].strip() if out else ""
            if first and first.startswith("100."):
                return first
        except Exception:
            pass
    return None


def load_or_create_config() -> Dict[str, Any]:
    """Load persistent bridge_config.json or initialize it with sensible defaults."""
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        changed = False
        defaults = {
            "port": DEFAULT_PORT,
            "host": "127.0.0.1",
            "default_detector": "4b",
            "default_candidates": 2,
            "default_ctx_size": 4096,
            "idle_unload_seconds": DEFAULT_IDLE_UNLOAD_SECONDS,
            "vm_tunnel_remote_port": DEFAULT_VM_TUNNEL_REMOTE_PORT,
        }
        if not cfg.get("token") and cfg.get("api_token"):
            cfg["token"] = cfg["api_token"]
        if not cfg.get("token"):
            cfg["token"] = secrets.token_urlsafe(32)
            changed = True
        for k, v in defaults.items():
            if k not in cfg:
                cfg[k] = v
                changed = True
        if changed:
            CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        return cfg

    cfg = {
        "host": "127.0.0.1",
        "port": DEFAULT_PORT,
        "token": secrets.token_urlsafe(32),
        "default_detector": "4b",
        "default_candidates": 2,
        "default_ctx_size": 4096,
        "idle_unload_seconds": DEFAULT_IDLE_UNLOAD_SECONDS,
        "vm_tunnel_remote_port": DEFAULT_VM_TUNNEL_REMOTE_PORT,
    }
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return cfg


def query_gpu_info() -> Optional[Dict[str, Any]]:
    """Query NVIDIA GPU stats via nvidia-smi."""
    try:
        kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.free,memory.total,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
            **kwargs,
        ).strip()
        if not out:
            return None
        parts = [p.strip() for p in out.splitlines()[0].split(",")]
        if len(parts) < 6:
            return None
        return {
            "name": parts[0],
            "vram_used_mib": int(round(float(parts[1]))),
            "vram_free_mib": int(round(float(parts[2]))),
            "vram_total_mib": int(round(float(parts[3]))),
            "gpu_util_pct": int(round(float(parts[4]))),
            "temp_c": int(round(float(parts[5]))),
        }
    except Exception:
        return None


def _query_free_vram_gib() -> float:
    info = query_gpu_info()
    if info and "vram_free_mib" in info:
        return float(info["vram_free_mib"]) / 1024.0
    return 0.0


def is_warm_server_online(url: str = f"http://127.0.0.1:{WARM_SERVER_PORT}/health") -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1.2) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def is_studio_gui_running() -> bool:
    if os.name != "nt":
        return False
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq Local AI Studio.exe", "/NH"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return "Local AI Studio.exe" in out
    except Exception:
        return False


def stop_owned(proc):
    """Popen retains the original Windows process handle even after PID recycling."""
    if proc is None:
        return False
    if proc.poll() is not None:
        proc.wait()
        return False
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    return True


def creation_time(proc):
    if os.name != "nt":
        return time.time()
    import ctypes

    values = [ctypes.c_ulonglong() for _ in range(4)]
    if ctypes.windll.kernel32.GetProcessTimes(
        ctypes.c_void_p(int(proc._handle)), *[ctypes.byref(v) for v in values]
    ):
        return values[0].value
    raise ctypes.WinError()


class BridgeDetectorProxy:
    """Thin adapter passed to studio_worker actions that delegates .analyze() to the warm Mesmer subprocess."""

    def __init__(self, manager: "GPUResidentManager", model_key: str, device_pref: str = "auto"):
        self._mgr = manager
        self.model_key = model_key
        self.device_pref = device_pref

    def analyze(self, text: str) -> Dict[str, Any]:
        return self._mgr.mesmer_analyze(text, model_key=self.model_key, device_pref=self.device_pref)


class GPUResidentManager:
    """Manages time-sliced CUDA residency between Humanizer-12B (llama-server) and Mesmer 4B/9B worker.

    Guarantees:
      - Zero VRAM leaks: terminating mesmer_worker.py or llama-server.exe releases 100% of VRAM.
      - Desklib can stay beside the humanizer and falls back to CPU on tight VRAM.
      - ~0.17s warm detections between repeated detect/verify calls.
      - Automatic idle VRAM unload after idle_unload_seconds of inactivity.
    """

    def __init__(self, idle_unload_seconds: int = DEFAULT_IDLE_UNLOAD_SECONDS) -> None:
        self._lock = threading.RLock()
        self.cancel_event = None
        self.llama_model = None
        self.llama_created = self.mesmer_created = None
        self.rpc_timeout = 180
        self.lease = None
        self.idle_unload_seconds = max(60, int(idle_unload_seconds))
        self.last_activity_mono = time.monotonic()

        # Managed llama-server state
        self.llama_proc: Optional[subprocess.Popen] = None
        self.llama_pid: Optional[int] = None
        self.llama_ctx_size: Optional[int] = None
        self.llama_managed: bool = False

        # Persistent Mesmer subprocess state
        self.mesmer_proc: Optional[subprocess.Popen] = None
        self.mesmer_stderr_fh: Optional[Any] = None
        self.mesmer_model: Optional[str] = None
        self.mesmer_device: Optional[str] = None

    def touch(self) -> None:
        self.last_activity_mono = time.monotonic()

    def _is_mesmer_alive(self) -> bool:
        return self.mesmer_proc is not None and self.mesmer_proc.poll() is None

    def checkpoint(self):
        if self.cancel_event and self.cancel_event.is_set():
            raise InterruptedError("GPU job cancelled")

    def interrupt(self):
        if self.cancel_event:
            self.cancel_event.set()
        # Never take the RPC lock while the reader is waiting for this child.
        for proc in (self.mesmer_proc, self.llama_proc):
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass

    def _stop_mesmer_sync(self):
        proc = self.mesmer_proc
        stopped = stop_owned(proc)
        if proc:
            for pipe in (proc.stdin, proc.stdout):
                if pipe:
                    pipe.close()
        if self.mesmer_stderr_fh:
            self.mesmer_stderr_fh.close()
        self.mesmer_proc = self.mesmer_stderr_fh = self.mesmer_model = self.mesmer_device = (
            self.mesmer_created
        ) = None
        return stopped

    def _ensure_mesmer_proc(self) -> subprocess.Popen:
        if self._is_mesmer_alive():
            assert self.mesmer_proc is not None
            return self.mesmer_proc
        self._stop_mesmer_sync()
        py = str(PYTHON_EXE) if PYTHON_EXE.exists() else sys.executable
        if not MESMER_WORKER_SCRIPT.exists():
            raise RuntimeError(f"Mesmer worker script not found: {MESMER_WORKER_SCRIPT}")
        kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        self.mesmer_stderr_fh = open(MESMER_STDERR_LOG, "a", encoding="utf-8", buffering=1)
        proc = OwnedProcess(
            [py, "-u", str(MESMER_WORKER_SCRIPT)],
            cwd=str(BACKEND_DIR),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.mesmer_stderr_fh,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **kwargs,
        )
        self.mesmer_proc = proc
        self.mesmer_created = creation_time(proc)
        return proc

    def _mesmer_rpc(self, payload, retry_once=True):
        with self._lock:
            for attempt in range(2):
                self.checkpoint()
                proc = self._ensure_mesmer_proc()
                rid = uuid.uuid4().hex
                replies = queue.Queue(1)

                def exchange(proc=proc, rid=rid, replies=replies):
                    try:
                        proc.stdin.write(json.dumps(dict(payload, request_id=rid), ensure_ascii=False) + "\n")
                        proc.stdin.flush()
                        replies.put(json.loads(proc.stdout.readline()))
                    except Exception as exc:
                        replies.put(exc)

                threading.Thread(target=exchange, daemon=True).start()
                try:
                    reply = replies.get(timeout=self.rpc_timeout)
                    if not isinstance(reply, dict) or reply.get("request_id") != rid:
                        raise ConnectionError("Detector RPC transport failure or wrong request ID")
                except (queue.Empty, ConnectionError) as exc:
                    self._stop_mesmer_sync()
                    self.checkpoint()
                    if attempt or not retry_once:
                        raise ConnectionError("Detector worker timed out or disconnected") from exc
                    continue
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "Detector failed")
                return reply

    def _stop_managed_llama_sync(self, force_external=False):
        stopped = stop_owned(self.llama_proc)
        self.llama_managed = False
        self.llama_proc = self.llama_pid = self.llama_ctx_size = self.llama_model = self.llama_created = None
        return stopped

    def start_warm_llama_sync(self, ctx_size: int = 4096, model_id=None) -> Dict[str, Any]:
        with self._lock:
            self.touch()
            url = f"http://127.0.0.1:{WARM_SERVER_PORT}"

            self.checkpoint()
            model = SW.models.resolve(model_id)
            if self._is_mesmer_alive() and self.mesmer_model != "desklib":
                self._stop_mesmer_sync()
            if self.llama_proc and self.llama_proc.poll() is not None:
                self._stop_managed_llama_sync()
            if is_warm_server_online(f"{url}/health"):
                if SW.models.matches(url, model) and (
                    not self.llama_managed or ctx_size <= self.llama_ctx_size
                ):
                    return dict(
                        warm_server_online=True,
                        already_running=True,
                        managed=self.llama_managed,
                        url=url,
                        pid=self.llama_pid,
                        ctx_size=self.llama_ctx_size,
                        model_id=model["id"],
                    )
                if not self.llama_managed:
                    raise RuntimeError("External server on port 8080 has a different model")
                self._stop_managed_llama_sync()
            elif self.llama_proc:
                self._stop_managed_llama_sync()
            if self._is_mesmer_alive():
                self._stop_mesmer_sync()
            bin_dir = LLAMA_SERVER_EXE.parent
            env = os.environ.copy()
            env["PATH"] = f"{bin_dir};{env.get('PATH', '')}"
            kwargs: Dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

            slots = SW.HT.parallel_slots(ctx_size)
            log_fh = open(LLAMA_SERVER_LOG, "wb")
            try:
                proc = OwnedProcess(
                    [
                        str(LLAMA_SERVER_EXE),
                        "--model",
                        model["file_path"],
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(WARM_SERVER_PORT),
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
                    ],
                    cwd=str(bin_dir),
                    env=env,
                    stdout=log_fh,
                    stderr=log_fh,
                    **kwargs,
                )
            finally:
                log_fh.close()

            self.llama_proc = proc
            self.llama_created = creation_time(proc)
            self.llama_model = model["id"]
            deadline = time.monotonic() + 90.0
            while time.monotonic() < deadline:
                self.checkpoint()
                rc = proc.poll()
                if rc is not None:
                    self._stop_managed_llama_sync()
                    tail = ""
                    try:
                        tail = LLAMA_SERVER_LOG.read_text(encoding="utf-8", errors="replace")[-800:].strip()
                    except Exception:
                        pass
                    raise RuntimeError(f"llama-server exited early (code {rc}): {tail}")
                if is_warm_server_online(f"{url}/health") and SW.models.matches(url, model):
                    self.llama_proc = proc
                    self.llama_pid = proc.pid
                    self.llama_ctx_size = int(ctx_size)
                    self.llama_managed = True
                    self.touch()
                    return {
                        "warm_server_online": True,
                        "already_running": False,
                        "managed": True,
                        "model_id": model["id"],
                        "url": url,
                        "pid": proc.pid,
                        "ctx_size": int(ctx_size),
                    }
                time.sleep(0.3)

            self._stop_managed_llama_sync()
            raise RuntimeError("Timed out waiting for Humanizer-12B warm server to become ready.")

    def acquire_humanizer(self, ctx_size: int = 4096, model_id=None) -> str:
        res = self.start_warm_llama_sync(ctx_size=ctx_size, model_id=model_id)
        return str(res["url"])

    def acquire_detector(
        self,
        detector_model: str = "4b",
        device_pref: str = "auto",
    ) -> Tuple[BridgeDetectorProxy, str, str]:
        with self._lock:
            self.touch()
            det_key = _normalize_detector_model(detector_model)
            needed_gib = {"9b": 10.2, "4b": 5.6, "desklib": 2.75}[det_key]

            if device_pref != "cpu" and self.llama_managed and is_warm_server_online():
                if _query_free_vram_gib() < needed_gib:
                    if det_key == "desklib":
                        if self.mesmer_model != det_key or self.mesmer_device != "cuda":
                            device_pref = "cpu"
                    else:
                        self._stop_managed_llama_sync(force_external=False)

            self.checkpoint()

            resp = self._mesmer_rpc({"cmd": "ensure", "model": det_key, "device_pref": device_pref})
            self.mesmer_model = str(resp.get("model") or det_key)
            self.mesmer_device = str(resp.get("device") or "cpu")
            self.touch()
            return (
                BridgeDetectorProxy(self, self.mesmer_model, device_pref),
                self.mesmer_device,
                self.mesmer_model,
            )

    def mesmer_analyze(self, text: str, model_key: str = "4b", device_pref: str = "auto") -> Dict[str, Any]:
        with self._lock:
            self.touch()
            self.checkpoint()
            resp = self._mesmer_rpc(
                {"cmd": "analyze", "text": text, "model": model_key, "device_pref": device_pref}
            )
            self.mesmer_model = str(resp.get("model") or model_key)
            self.mesmer_device = str(resp.get("device") or self.mesmer_device or "cpu")
            self.touch()
            return resp["result"]

    def release_detector(self, _det: Any) -> None:
        # Keep Mesmer resident & warm until llama-server needs VRAM or idle timeout fires.
        self.touch()

    def stop_all_sync(self, close_gui: bool = False, force_external_llama: bool = False) -> Dict[str, Any]:
        with self._lock:
            stopped_mesmer = self._stop_mesmer_sync()
            stopped_llama = self._stop_managed_llama_sync(force_external=force_external_llama)
            self.release_lease()
            stopped_gui = False
            return {
                "stopped_warm_server": stopped_llama,
                "stopped_mesmer_worker": stopped_mesmer,
                "warm_server_online": is_warm_server_online(),
                "mesmer_warm_model": self.mesmer_model,
                "stopped_gui": stopped_gui,
                "studio_gui_running": is_studio_gui_running(),
            }

    def release_lease(self):
        if self.lease is not None:
            self.lease.__exit__(None, None, None)
            self.lease = None

    def idle_unload_if_expired_sync(self) -> bool:
        with self._lock:
            idle_for = time.monotonic() - self.last_activity_mono
            if idle_for < self.idle_unload_seconds:
                return False
            has_managed_llama = self.llama_managed and (
                (self.llama_proc is not None and self.llama_proc.poll() is None) or is_warm_server_online()
            )
            has_mesmer = self._is_mesmer_alive()
            if not has_managed_llama and not has_mesmer:
                self.release_lease()
                return False
            self._stop_mesmer_sync()
            if has_managed_llama:
                self._stop_managed_llama_sync(force_external=False)
            self.release_lease()
            print(f"[idle-unload] Unloaded GPU models after {int(idle_for)}s of inactivity.")
            return True

    def on_event(self, event: Dict[str, Any]) -> None:
        """Capture live studio_worker progress events for the desktop Agent Queue dashboard."""
        if not isinstance(event, dict):
            return
        if event.get("type") == "progress":
            with _TELEMETRY_LOCK:
                if ACTIVE_JOB["running"]:
                    if event.get("stage") is not None:
                        ACTIVE_JOB["stage"] = str(event.get("stage"))
                    if event.get("percent") is not None:
                        try:
                            ACTIVE_JOB["percent"] = round(float(event.get("percent")), 1)
                        except Exception:
                            pass
                    if event.get("detail") is not None:
                        ACTIVE_JOB["detail"] = str(event.get("detail"))[:180]
                    tps_val = event.get("tps") if event.get("tps") is not None else event.get("tok_per_s")
                    if tps_val is not None:
                        try:
                            val_f = round(float(tps_val), 1)
                            if val_f > 0:
                                ACTIVE_JOB["tok_per_s"] = val_f
                        except Exception:
                            pass

    def resident_model_label(self) -> str:
        if self._is_mesmer_alive() and self.mesmer_model:
            return f"mesmer_{self.mesmer_model}"
        if self.llama_proc and self.llama_proc.poll() is None:
            return self.llama_model or "humanizer-12b"
        return "idle"

    def idle_seconds_remaining(self) -> Optional[int]:
        if self.resident_model_label() == "idle":
            return None
        if ACTIVE_JOB["running"] or QUEUE_WAITING > 0:
            return self.idle_unload_seconds
        rem = self.idle_unload_seconds - (time.monotonic() - self.last_activity_mono)
        return max(0, int(round(rem)))


GPU_MANAGER = GPUResidentManager()


def _normalize_detector_model(detector_model: str) -> str:
    dm = (detector_model or "4b").strip().lower()
    return SW._resolve_detector_spec(dm)[0]


def _build_paragraph_spans(
    source_text: Optional[str],
    blocks: Optional[List[Dict[str, Any]]] = None,
) -> List[Tuple[int, int, int, str]]:
    """Return [(para_index, start, end, preview)] for mapping sentence offsets -> paragraphs."""
    spans: List[Tuple[int, int, int, str]] = []
    if blocks:
        offset = 0
        for blk in blocks:
            txt = str(blk.get("text") or "")
            p_idx = int(blk.get("index", len(spans)))
            start = offset
            end = start + len(txt)
            spans.append((p_idx, start, end, txt[:110].strip()))
            offset = end + 2  # blocks are joined by "\n\n" in extract_docx_plain_text
        return spans
    if not source_text:
        return spans
    parts = re.split(r"(\r?\n[ \t]*\r?\n)", source_text)
    offset = 0
    p_idx = 0
    for i, part in enumerate(parts):
        start = offset
        end = offset + len(part)
        offset = end
        if i % 2 == 0 and part.strip():
            spans.append((p_idx, start, end, " ".join(part.split())[:110]))
            p_idx += 1
    return spans


def _map_offset_to_para(start: int, end: int, para_spans: List[Tuple[int, int, int, str]]) -> Optional[int]:
    if not para_spans:
        return None
    mid = (start + end) // 2
    for p_idx, a, b, _ in para_spans:
        if a <= mid <= b:
            return p_idx
    return None


def _extract_sentence_entry(
    s: Dict[str, Any],
    sent_idx: int,
    para_spans: List[Tuple[int, int, int, str]],
) -> Dict[str, Any]:
    s_probs = s.get("probs") or {}
    p_vec = s.get("p") if isinstance(s.get("p"), (list, tuple)) and len(s.get("p")) >= 3 else None
    h_p = float(p_vec[0]) if p_vec is not None else float(s_probs.get("human", s.get("human", 0.0)))
    a_p = float(p_vec[1]) if p_vec is not None else float(s_probs.get("ai", s.get("ai", 0.0)))
    ae_p = float(p_vec[2]) if p_vec is not None else float(s_probs.get("ai_edited", s.get("ai_edited", 0.0)))
    sa = int(s.get("start", 0))
    sb = int(s.get("end", sa))
    p_idx = _map_offset_to_para(sa, sb, para_spans)
    entry: Dict[str, Any] = {
        "sentence_index": sent_idx,
        "label": s.get("label") or s.get("verdict") or "human",
        "human_prob": round(h_p, 4),
        "ai_prob": round(a_p, 4),
        "ai_edited_prob": round(ae_p, 4),
        "text": (s.get("text") or "").strip(),
    }
    if p_idx is not None:
        entry["paragraph_index"] = p_idx
    return entry


def _summarize_mesmer(
    m: Optional[Dict[str, Any]],
    max_flagged: int = 12,
    compact: bool = False,
    source_text: Optional[str] = None,
    blocks: Optional[List[Dict[str, Any]]] = None,
    include_paragraphs: bool = False,
) -> Optional[Dict[str, Any]]:
    """Produce a compact or diagnostic summary of a Mesmer result.

    - compact=True (used for 'before' scores): returns only verdict/probs/words (cuts 60-75% tokens).
    - compact=False (used for 'after' & detect_*): includes flagged_sentences, flagged_sentences_total,
      paragraph_index mapping, top_suspect_sentences whenever human_prob < 0.85 or verdict != 'human'
      (so failing scores never leave the agent flying blind with flagged_sentences: []), and worst_paragraphs.
    """
    if not m:
        return None
    probs = m.get("probs") or {}
    if probs.get("human") is None:
        return dict(
            status=m.get("status", "insufficient_text"),
            verdict=None,
            human_prob=None,
            ai_prob=None,
            ai_edited_prob=None,
            flagged_fraction=None,
            flagged_sentences_total=0,
            words=m.get("words"),
        )
    human_prob = round(float(probs["human"]), 4)
    ai_prob = round(float(probs.get("ai", 0.0)), 4)
    ai_edited_prob = round(float(probs["ai_edited"]), 4) if probs.get("ai_edited") is not None else None
    verdict = m.get("verdict")

    base: Dict[str, Any] = {
        "verdict": verdict,
        "human_prob": human_prob,
        "ai_prob": ai_prob,
        "ai_edited_prob": ai_edited_prob,
        "flagged_fraction": m.get("flagged_fraction"),
        "words": m.get("words"),
    }
    if compact:
        return base

    para_spans = _build_paragraph_spans(source_text, blocks)
    raw_sents = m.get("sentences") or []
    all_entries: List[Dict[str, Any]] = []
    flagged_all: List[Dict[str, Any]] = []
    para_agg: Dict[int, Dict[str, Any]] = {}

    for s_idx, s in enumerate(raw_sents):
        entry = _extract_sentence_entry(s, s_idx, para_spans)
        all_entries.append(entry)
        if entry["label"] != "human":
            flagged_all.append(entry)
        p_idx = entry.get("paragraph_index")
        if p_idx is not None:
            agg = para_agg.get(p_idx)
            if agg is None:
                preview = next((pv for pi, _, _, pv in para_spans if pi == p_idx), entry["text"][:100])
                agg = {
                    "paragraph_index": p_idx,
                    "preview": preview,
                    "hps": [],
                    "flagged_count": 0,
                }
                para_agg[p_idx] = agg
            agg["hps"].append(entry["human_prob"])
            if entry["label"] != "human":
                agg["flagged_count"] += 1

    base["flagged_sentences_total"] = len(flagged_all)
    base["flagged_sentences"] = flagged_all[:max_flagged]

    # Always expose top_suspect_sentences whenever score is below strong-human bar or non-human verdict
    needs_diagnostics = (human_prob < 0.85) or (verdict != "human")
    if needs_diagnostics and all_entries:
        suspects = sorted(all_entries, key=lambda e: e["human_prob"])[:5]
        base["top_suspect_sentences"] = suspects

    if (include_paragraphs or needs_diagnostics) and para_agg:
        para_rows = []
        for agg in para_agg.values():
            hps = agg["hps"]
            para_rows.append(
                {
                    "paragraph_index": agg["paragraph_index"],
                    "preview": agg["preview"],
                    "min_human_prob": round(min(hps), 4),
                    "avg_human_prob": round(sum(hps) / len(hps), 4),
                    "sentence_count": len(hps),
                    "flagged_count": agg["flagged_count"],
                }
            )
        para_rows.sort(key=lambda r: (r["min_human_prob"], r["avg_human_prob"]))
        base["worst_paragraphs"] = para_rows[: (12 if include_paragraphs else 6)]

    return base


def _describe_job_request(action: str, req: Dict[str, Any]) -> Dict[str, Any]:
    """Build a short human-readable label and metadata dict for UI display (no sensitive bodies)."""
    det = SW.keys(req)[0]
    cands = req.get("best_of") or req.get("candidates")
    try:
        cands = int(cands) if cands is not None else None
    except Exception:
        cands = None

    label = action.replace("_", " ").title()
    if action in ("humanize_text", "detect_text", "surgical_reroll"):
        txt = str(req.get("text") or "").strip()
        words = len(re.findall(r"\S+", txt))
        label = f"{words} words"
    elif action in ("humanize_batch", "detect_batch"):
        items = req.get("items") or []
        ids = [str(it.get("id") or f"#{i + 1}") for i, it in enumerate(items[:3]) if isinstance(it, dict)]
        suffix = (
            f" ({', '.join(ids)}" + (f", +{len(items) - 3}" if len(items) > 3 else "") + ")" if ids else ""
        )
        label = f"{len(items)} item{'s' if len(items) != 1 else ''}{suffix}"
    elif action == "humanize_presentation":
        items = req.get("items") or []
        label = f"{len(items)} slide slot{'s' if len(items) != 1 else ''}"
    elif action in ("humanize_files", "detect_files"):
        paths = req.get("paths") or []
        names = [Path(str(p)).name for p in paths[:2]]
        label = (
            ", ".join(names) + (f" (+{len(paths) - 2})" if len(paths) > 2 else "") if names else "Document"
        )
        preset = str(req.get("format_preset") or "").strip()
        if action == "humanize_files" and preset:
            label = f"{label} [{preset}]"

    return {
        "label": label[:120],
        "detector_model": det,
        "candidates": cands,
    }


def _summarize_job_result(action: str, result: Any) -> str:
    """Summarize a completed studio_worker result into a concise UI badge string."""
    if not isinstance(result, dict):
        return "Completed"
    try:
        if action in ("humanize_text", "surgical_reroll"):
            m = result.get("mesmer_after") or result.get("mesmer_before")
            if isinstance(m, dict):
                hp = float((m.get("probs") or {}).get("human", 0.0)) * 100.0
                verdict = str(m.get("verdict") or "").replace("_", "-")
                return f"{verdict.title()} {hp:.1f}%"
            return "Humanized"
        if action == "detect_text":
            m = result.get("mesmer") or result
            hp = float((m.get("probs") or {}).get("human", 0.0)) * 100.0
            verdict = str(m.get("verdict") or "").replace("_", "-")
            return f"{verdict.title()} {hp:.1f}%"
        if action == "humanize_batch":
            items = result.get("items") or []
            passed = sum(
                1
                for it in items
                if isinstance(it, dict)
                and isinstance(it.get("mesmer_after"), dict)
                and (it["mesmer_after"].get("probs") or {}).get("human", 0.0) >= 0.75
            )
            return f"{passed}/{len(items)} passed"
        if action == "detect_batch":
            items = result.get("items") or []
            return f"{len(items)} items scanned"
        if action == "humanize_presentation":
            items = result.get("items") or []
            rew = sum(1 for it in items if isinstance(it, dict) and not it.get("skipped_reason"))
            return f"{rew}/{len(items)} slots rewritten"
        if action == "humanize_files":
            files = result.get("files") or []
            if files and isinstance(files[0], dict):
                m = files[0].get("mesmer_after")
                if isinstance(m, dict):
                    hp = float((m.get("probs") or {}).get("human", 0.0)) * 100.0
                    verdict = str(m.get("verdict") or "").replace("_", "-")
                    return f"{verdict.title()} {hp:.1f}%"
            return f"{len(files)} file(s) humanized"
        if action == "detect_files":
            files = result.get("files") or []
            if files and isinstance(files[0], dict):
                m = files[0].get("mesmer")
                if isinstance(m, dict):
                    hp = float((m.get("probs") or {}).get("human", 0.0)) * 100.0
                    verdict = str(m.get("verdict") or "").replace("_", "-")
                    return f"{verdict.title()} {hp:.1f}%"
            return f"{len(files)} file(s) scanned"
    except Exception:
        pass
    return "Completed"


async def run_engine_action(action: str, req: Dict[str, Any], timeout_s: float = 600.0) -> Dict[str, Any]:
    """Run a studio_worker action in a worker thread under FIFO GPU_LOCK using GPUResidentManager."""
    global QUEUE_WAITING
    if action not in SW.ACTIONS:
        raise ValueError(f"Unknown action: {action}")

    ctx = _REQUEST_CTX.get() or {}
    source = ctx.get("source") or "Agent"
    transport = ctx.get("transport") or "API"
    desc = _describe_job_request(action, req)
    job = _ASYNC_JOB.get()
    job_id = job["job_id"] if job else f"job-{next(_JOB_SEQ)}"
    queued_at = time.time()
    q_entry: Dict[str, Any] = {
        "id": job_id,
        "action": action,
        "label": desc["label"],
        "source": source,
        "transport": transport,
        "detector_model": desc["detector_model"],
        "candidates": desc["candidates"],
        "queued_at": queued_at,
    }

    with _TELEMETRY_LOCK:
        QUEUE_WAITING += 1
        QUEUED_JOBS.append(q_entry)

    acquired = False
    started_at: Optional[float] = None
    wait_s = 0.0
    try:
        async with GPU_LOCK:
            started_at = time.time()
            wait_s = round(max(0.0, started_at - queued_at), 1)
            with _TELEMETRY_LOCK:
                QUEUE_WAITING = max(0, QUEUE_WAITING - 1)
                QUEUED_JOBS[:] = [q for q in QUEUED_JOBS if q["id"] != job_id]
                acquired = True
                ACTIVE_JOB.update(
                    {
                        "running": True,
                        "id": job_id,
                        "action": action,
                        "label": desc["label"],
                        "source": source,
                        "transport": transport,
                        "detector_model": desc["detector_model"],
                        "candidates": desc["candidates"],
                        "queued_at": queued_at,
                        "started_at": started_at,
                        "wait_s": wait_s,
                        "stage": "starting",
                        "percent": 2.0,
                        "detail": f"Running {action.replace('_', ' ')}...",
                        "tok_per_s": None,
                    }
                )
            GPU_MANAGER.touch()
            status_label = "ok"
            summary = "Completed"
            err_msg: Optional[str] = None
            try:
                fn = SW.ACTIONS[action]
                if job is not None:
                    job.update(status="running", stage="starting")
                result = await EXECUTOR.execute(GPU_MANAGER, lambda: fn(req, GPU_MANAGER), timeout_s, job)
                summary = _summarize_job_result(action, result)
                return result
            except asyncio.TimeoutError:
                status_label = "timeout"
                err_msg = f"Timed out after {int(timeout_s)}s"
                raise RuntimeError(f"Job '{action}' timed out after {int(timeout_s)}s.")
            except BaseException as exc:
                status_label = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
                err_msg = str(exc)[:200] or type(exc).__name__
                raise
            finally:
                finished_at = time.time()
                duration_s = round(max(0.0, finished_at - (started_at or finished_at)), 2)
                with _TELEMETRY_LOCK:
                    RECENT_JOBS.appendleft(
                        {
                            "id": job_id,
                            "action": action,
                            "label": desc["label"],
                            "source": source,
                            "transport": transport,
                            "detector_model": desc["detector_model"],
                            "candidates": desc["candidates"],
                            "status": status_label,
                            "summary": summary if status_label == "ok" else (err_msg or status_label),
                            "error": err_msg,
                            "queued_at": queued_at,
                            "started_at": started_at,
                            "finished_at": finished_at,
                            "wait_s": wait_s,
                            "duration_s": duration_s,
                        }
                    )
                    ACTIVE_JOB.update(
                        {
                            "running": False,
                            "id": None,
                            "action": None,
                            "label": None,
                            "source": None,
                            "transport": None,
                            "detector_model": None,
                            "candidates": None,
                            "queued_at": None,
                            "started_at": None,
                            "wait_s": 0.0,
                            "stage": None,
                            "percent": 0.0,
                            "detail": None,
                            "tok_per_s": None,
                        }
                    )
                GPU_MANAGER.touch()
    finally:
        if not acquired:
            with _TELEMETRY_LOCK:
                QUEUE_WAITING = max(0, QUEUE_WAITING - 1)
                QUEUED_JOBS[:] = [q for q in QUEUED_JOBS if q["id"] != job_id]
                RECENT_JOBS.appendleft(
                    {
                        "id": job_id,
                        "action": action,
                        "label": desc["label"],
                        "source": source,
                        "transport": transport,
                        "detector_model": desc["detector_model"],
                        "candidates": desc["candidates"],
                        "status": "cancelled",
                        "summary": "Cancelled while queued",
                        "error": "Cancelled before starting",
                        "queued_at": queued_at,
                        "started_at": None,
                        "finished_at": time.time(),
                        "wait_s": round(max(0.0, time.time() - queued_at), 1),
                        "duration_s": 0.0,
                    }
                )


def _piece_preservation_stats(pieces: List[Dict[str, Any]]) -> Dict[str, Any]:
    added = sum(len(p.get("added_numbers") or []) for p in pieces)
    miss_num = sum(len(p.get("missing_numbers") or []) for p in pieces)
    miss_url = sum(len(p.get("missing_urls") or []) for p in pieces)
    miss_quote = sum(len(p.get("missing_quotes") or []) for p in pieces)
    miss_cite = sum(len(p.get("missing_citations") or []) for p in pieces)
    return {
        "numbers_preserved": (miss_num + added) == 0,
        "added_numbers_count": added,
        "urls_preserved": miss_url == 0,
        "quotes_preserved": miss_quote == 0,
        "citations_preserved": miss_cite == 0,
        "missing_numbers_count": miss_num,
        "missing_urls_count": miss_url,
        "missing_quotes_count": miss_quote,
        "missing_citations_count": miss_cite,
    }


async def exec_start_humanizer_studio(
    ctx_size: int = 4096,
    launch_gui: bool = False,
    model_id=None,
) -> Dict[str, Any]:
    async with GPU_LOCK:
        result = await EXECUTOR.execute(
            GPU_MANAGER, lambda: GPU_MANAGER.start_warm_llama_sync(int(ctx_size), model_id), 100
        )
    gui_launched = False
    if launch_gui and STUDIO_EXE.exists() and not is_studio_gui_running():
        try:
            subprocess.Popen(
                [str(STUDIO_EXE)],
                cwd=str(STUDIO_DIR),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            gui_launched = True
        except Exception as exc:
            result["gui_error"] = str(exc)
    result["gui_launched"] = gui_launched
    result["studio_gui_running"] = is_studio_gui_running() or gui_launched
    return result


async def exec_stop_humanizer_studio(close_gui: bool = False) -> Dict[str, Any]:
    async with GPU_LOCK:
        return await asyncio.to_thread(GPU_MANAGER.stop_all_sync, False, False)


def refresh_telemetry():
    _CACHE.update(
        tailscale_ip=detect_tailscale_ip(),
        gpu=query_gpu_info(),
        warm_server_online=is_warm_server_online(),
        studio_gui_running=is_studio_gui_running(),
    )


def get_studio_status() -> Dict[str, Any]:
    now = time.time()
    with _TELEMETRY_LOCK:
        is_running = bool(ACTIVE_JOB["running"])
        started_at = ACTIVE_JOB["started_at"]
        elapsed = round(max(0.0, now - started_at), 1) if (is_running and started_at) else None
        active_job_snapshot = (
            {
                "id": ACTIVE_JOB["id"],
                "action": ACTIVE_JOB["action"],
                "label": ACTIVE_JOB["label"],
                "source": ACTIVE_JOB["source"],
                "transport": ACTIVE_JOB["transport"],
                "detector_model": ACTIVE_JOB["detector_model"],
                "candidates": ACTIVE_JOB["candidates"],
                "queued_at": ACTIVE_JOB["queued_at"],
                "started_at": started_at,
                "wait_s": ACTIVE_JOB["wait_s"],
                "elapsed_s": elapsed,
                "stage": ACTIVE_JOB["stage"],
                "percent": ACTIVE_JOB["percent"],
                "detail": ACTIVE_JOB["detail"],
                "tok_per_s": ACTIVE_JOB["tok_per_s"],
            }
            if is_running
            else None
        )
        queued_snapshot = [
            {
                "id": q["id"],
                "position": idx + 1,
                "action": q["action"],
                "label": q["label"],
                "source": q["source"],
                "transport": q["transport"],
                "detector_model": q["detector_model"],
                "candidates": q["candidates"],
                "queued_at": q["queued_at"],
                "waiting_s": round(max(0.0, now - q["queued_at"]), 1),
            }
            for idx, q in enumerate(QUEUED_JOBS)
        ]
        recent_snapshot = list(RECENT_JOBS)[:25]
        q_waiting = len(queued_snapshot)

    t_proc = _TUNNEL_PROC.get("proc")
    tunnel_connected = bool(t_proc is not None and t_proc.poll() is None)

    return {
        "service": "local-ai-studio-bridge",
        "instance_id": _INSTANCE,
        "owned_processes": {
            "llama_pid": GPU_MANAGER.llama_pid,
            "llama_created": GPU_MANAGER.llama_created,
            "mesmer_pid": getattr(GPU_MANAGER.mesmer_proc, "pid", None),
            "mesmer_created": GPU_MANAGER.mesmer_created,
        },
        "version": BRIDGE_VERSION,
        "tailscale_ip": _CACHE.get("tailscale_ip"),
        "vm_tunnel_connected": tunnel_connected,
        "gpu": _CACHE.get("gpu"),
        "resident_gpu_model": GPU_MANAGER.resident_model_label(),
        "warm_server_online": _CACHE.get("warm_server_online"),
        "warm_server_managed": GPU_MANAGER.llama_managed,
        "gpu_reserved": GPU_MANAGER.lease is not None,
        "warm_server_pid": GPU_MANAGER.llama_pid,
        "mesmer_warm_model": GPU_MANAGER.mesmer_model if GPU_MANAGER._is_mesmer_alive() else None,
        "mesmer_warm_device": GPU_MANAGER.mesmer_device if GPU_MANAGER._is_mesmer_alive() else None,
        "idle_unload_seconds": GPU_MANAGER.idle_unload_seconds,
        "idle_seconds_remaining": GPU_MANAGER.idle_seconds_remaining(),
        "studio_gui_running": _CACHE.get("studio_gui_running"),
        "models": {
            "humanizer_12b_q6k": HUMANIZER_MODEL.exists(),
            "mesmer_4b": (DETECTOR_4B_DIR / "int8" / "model.safetensors").exists(),
            "mesmer_9b": (DETECTOR_9B_DIR / "int8" / "model.safetensors").exists(),
        },
        "busy": is_running,
        "queue_waiting": q_waiting,
        "queue_depth": q_waiting + (1 if is_running else 0),
        "active_action": ACTIVE_JOB["action"] if is_running else None,
        "active_elapsed_s": elapsed,
        "active_job": active_job_snapshot,
        "queued_jobs": queued_snapshot,
        "recent_jobs": recent_snapshot,
    }


async def exec_humanize_text(
    text: str,
    mode: str = "humanize_verify",
    candidates: int = 2,
    detector_model: str = "4b",
    score_before: bool = True,
    auto_reroll: bool = True,
    target_human_prob: float = 0.82,
    max_rerolls: int = 2,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    clean_punctuation: bool = True,
    verify_strict: bool = False,
    compact: bool = True,
    ctx_size: int = 4096,
    min_words: Optional[int] = None,
    max_words: Optional[int] = None,
    target_words: Optional[int] = None,
    word_count_mode: str = "flexible",
    count_scope: str = "all",
    model_id: Optional[str] = None,
    strict_preservation: bool = True,
    locked_terms: Optional[List[str]] = None,
    reading_level: str = "default",
    acceptance_policy: str = "primary_only",
    rewrite_scope: str = "all",
    assignment_safe: bool = False,
    consensus_gate: bool = False,
    cross_model_escalation: bool = False,
) -> Dict[str, Any]:
    if not text or not text.strip():
        raise ValueError("Input text cannot be empty.")

    m = (mode or "humanize_verify").strip().lower()
    worker_mode = "humanize_only" if m in ("humanize_fast", "humanize_only", "fast") else "humanize_verify"
    best_of = 1 if worker_mode == "humanize_only" else max(1, min(6, int(candidates)))
    det_key = _normalize_detector_model(detector_model)

    data = await run_engine_action(
        "humanize_text",
        {
            "min_words": min_words,
            "max_words": max_words,
            "target_words": target_words,
            "word_count_mode": word_count_mode,
            "count_scope": count_scope,
            "model_id": model_id,
            "strict_preservation": strict_preservation,
            "locked_terms": locked_terms,
            "reading_level": reading_level,
            "acceptance_policy": acceptance_policy,
            "rewrite_scope": rewrite_scope,
            "assignment_safe": assignment_safe,
            "consensus_gate": consensus_gate,
            "cross_model_escalation": cross_model_escalation,
            "text": text,
            "mode": worker_mode,
            "best_of": best_of,
            "score_before": bool(score_before) and worker_mode == "humanize_verify",
            "auto_reroll": bool(auto_reroll) and worker_mode == "humanize_verify",
            "target_human_prob": float(target_human_prob),
            "max_rerolls": max(0, min(4, int(max_rerolls))),
            "preserve_quotes": bool(preserve_quotes),
            "preserve_citations": bool(preserve_citations),
            "clean_punctuation": bool(clean_punctuation),
            "verify_strict": bool(verify_strict) and worker_mode == "humanize_verify",
            "ctx_size": int(ctx_size),
            "detector_device": "auto",
            "detector_model": det_key,
        },
        timeout_s=600.0,
    )

    out_text = data.get("text", "")
    pieces = data.get("pieces") or []
    pres = _piece_preservation_stats(pieces)

    res: Dict[str, Any] = {
        "status": data.get("status", "ok"),
        "issues": data.get("issues", []),
        "strict_9b_skip_reason": data.get("strict_9b_skip_reason"),
        "preflight": data.get("preflight"),
        "escalated_model_id": data.get("escalated_model_id"),
        "word_count": data.get("word_count"),
        "humanized_text": out_text,
        "mode": "humanize_fast" if worker_mode == "humanize_only" else "humanize_verify",
        "detector_model_used": data.get("detector_model_used"),
        "detector_device_used": data.get("detector_device_used"),
        "before": _summarize_mesmer(data.get("mesmer_before"), compact=bool(compact), source_text=text),
        "after": _summarize_mesmer(data.get("mesmer_after"), compact=False, source_text=out_text),
        "rerolled_chunks": data.get("rerolled_chunks", 0),
        "rerolled_improved": data.get("rerolled_improved", 0),
        "reroll_rounds": data.get("reroll_rounds", 0),
        **pres,
        "avg_tps": data.get("avg_tps", 0.0),
        "seconds": data.get("seconds", 0.0),
    }
    if data.get("mesmer_after_strict_9b") is not None:
        res["after_strict_9b"] = _summarize_mesmer(
            data.get("mesmer_after_strict_9b"), compact=False, source_text=out_text
        )
        res["strict_9b_device_used"] = data.get("strict_9b_device_used")
    return res


async def exec_humanize_batch(
    items: List[Dict[str, Any]],
    mode: str = "humanize_verify",
    candidates: int = 2,
    detector_model: str = "4b",
    score_before: bool = True,
    auto_reroll: bool = True,
    target_human_prob: float = 0.82,
    max_rerolls: int = 2,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    clean_punctuation: bool = True,
    verify_strict: bool = False,
    compact: bool = True,
    ctx_size: int = 4096,
    min_words: Optional[int] = None,
    max_words: Optional[int] = None,
    target_words: Optional[int] = None,
    word_count_mode: str = "flexible",
    count_scope: str = "all",
    model_id: Optional[str] = None,
    strict_preservation: bool = True,
    locked_terms: Optional[List[str]] = None,
    reading_level: str = "default",
    acceptance_policy: str = "primary_only",
    rewrite_scope: str = "all",
    assignment_safe: bool = False,
    consensus_gate: bool = False,
    cross_model_escalation: bool = False,
) -> Dict[str, Any]:
    if not isinstance(items, list) or not items:
        raise ValueError("'items' must be a non-empty list of {id, text} objects.")

    m = (mode or "humanize_verify").strip().lower()
    worker_mode = "humanize_only" if m in ("humanize_fast", "humanize_only", "fast") else "humanize_verify"
    best_of = 1 if worker_mode == "humanize_only" else max(1, min(6, int(candidates)))
    det_key = _normalize_detector_model(detector_model)

    data = await run_engine_action(
        "humanize_batch",
        {
            "min_words": min_words,
            "max_words": max_words,
            "target_words": target_words,
            "word_count_mode": word_count_mode,
            "count_scope": count_scope,
            "model_id": model_id,
            "strict_preservation": strict_preservation,
            "locked_terms": locked_terms,
            "reading_level": reading_level,
            "acceptance_policy": acceptance_policy,
            "rewrite_scope": rewrite_scope,
            "assignment_safe": assignment_safe,
            "consensus_gate": consensus_gate,
            "cross_model_escalation": cross_model_escalation,
            "items": items,
            "mode": worker_mode,
            "best_of": best_of,
            "score_before": bool(score_before) and worker_mode == "humanize_verify",
            "auto_reroll": bool(auto_reroll) and worker_mode == "humanize_verify",
            "target_human_prob": float(target_human_prob),
            "max_rerolls": max(0, min(4, int(max_rerolls))),
            "preserve_quotes": bool(preserve_quotes),
            "preserve_citations": bool(preserve_citations),
            "clean_punctuation": bool(clean_punctuation),
            "verify_strict": bool(verify_strict) and worker_mode == "humanize_verify",
            "ctx_size": int(ctx_size),
            "detector_device": "auto",
            "detector_model": det_key,
        },
        timeout_s=900.0,
    )

    out_items: List[Dict[str, Any]] = []
    passed_count = 0
    all_num_ok = True
    all_quote_ok = True
    all_cite_ok = True

    for it in data.get("items") or []:
        h_text = it.get("humanized_text", "")
        pres = _piece_preservation_stats(it.get("pieces") or [])
        all_num_ok = all_num_ok and pres["numbers_preserved"]
        all_quote_ok = all_quote_ok and pres["quotes_preserved"]
        all_cite_ok = all_cite_ok and pres["citations_preserved"]
        after_sum = _summarize_mesmer(
            it.get("mesmer_after"), compact=False, max_flagged=8, source_text=h_text
        )
        if (
            after_sum
            and it.get("status", "ok") == "ok"
            and (after_sum.get("human_prob") or 0.0) >= target_human_prob
            and after_sum.get("verdict") == "human"
        ):
            passed_count += 1
        entry: Dict[str, Any] = {
            "id": it.get("id"),
            "humanized_text": h_text,
            "status": it.get("status", "ok"),
            "issues": it.get("issues", []),
            "word_count": it.get("word_count"),
            "strict_9b_skip_reason": it.get("strict_9b_skip_reason"),
            "preflight": it.get("preflight"),
            "escalated_model_id": it.get("escalated_model_id"),
            "strict_9b_device_used": it.get("strict_9b_device_used"),
            "before": _summarize_mesmer(
                it.get("mesmer_before"),
                compact=bool(compact),
                max_flagged=8,
                source_text=it.get("original_text"),
            ),
            "after": after_sum,
            "rerolled_chunks": it.get("rerolled_chunks", 0),
            "rerolled_improved": it.get("rerolled_improved", 0),
            **pres,
        }
        if not compact:
            entry["original_text"] = it.get("original_text", "")
        if it.get("mesmer_after_strict_9b") is not None:
            entry["after_strict_9b"] = _summarize_mesmer(
                it.get("mesmer_after_strict_9b"), compact=False, max_flagged=8, source_text=h_text
            )
        out_items.append(entry)

    return {
        "status": data.get("status", "ok"),
        "items": out_items,
        "text_map": data.get("text_map") or {},
        "summary": {
            "total_items": len(out_items),
            "passed_target_count": passed_count,
            "target_human_prob": float(target_human_prob),
            "all_numbers_preserved": all_num_ok,
            "all_quotes_preserved": all_quote_ok,
            "all_citations_preserved": all_cite_ok,
        },
        "mode": "humanize_fast" if worker_mode == "humanize_only" else "humanize_verify",
        "detector_model_used": data.get("detector_model_used"),
        "detector_device_used": data.get("detector_device_used"),
        "avg_tps": data.get("avg_tps", 0.0),
        "seconds": data.get("seconds", 0.0),
    }


async def exec_surgical_reroll(
    text: str,
    target_paragraphs: Optional[List[int]] = None,
    target_human_prob: float = 0.82,
    candidates: int = 3,
    max_rerolls: int = 2,
    detector_model: str = "4b",
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    clean_punctuation: bool = True,
    verify_strict: bool = False,
    compact: bool = True,
    ctx_size: int = 4096,
    min_words: Optional[int] = None,
    max_words: Optional[int] = None,
    target_words: Optional[int] = None,
    word_count_mode: str = "flexible",
    count_scope: str = "all",
    model_id: Optional[str] = None,
    strict_preservation: bool = True,
    locked_terms: Optional[List[str]] = None,
    reading_level: str = "default",
    acceptance_policy: str = "primary_only",
    rewrite_scope: str = "all",
    assignment_safe: bool = False,
    consensus_gate: bool = False,
    cross_model_escalation: bool = False,
) -> Dict[str, Any]:
    if not text or not text.strip():
        raise ValueError("Input text cannot be empty.")
    det_key = _normalize_detector_model(detector_model)
    data = await run_engine_action(
        "surgical_reroll",
        {
            "min_words": min_words,
            "max_words": max_words,
            "target_words": target_words,
            "word_count_mode": word_count_mode,
            "count_scope": count_scope,
            "model_id": model_id,
            "strict_preservation": strict_preservation,
            "locked_terms": locked_terms,
            "reading_level": reading_level,
            "acceptance_policy": acceptance_policy,
            "rewrite_scope": rewrite_scope,
            "assignment_safe": assignment_safe,
            "consensus_gate": consensus_gate,
            "cross_model_escalation": cross_model_escalation,
            "text": text,
            "target_paragraphs": target_paragraphs,
            "target_human_prob": float(target_human_prob),
            "candidates": max(1, min(6, int(candidates))),
            "max_rerolls": max(1, min(4, int(max_rerolls))),
            "preserve_quotes": bool(preserve_quotes),
            "preserve_citations": bool(preserve_citations),
            "clean_punctuation": bool(clean_punctuation),
            "verify_strict": bool(verify_strict),
            "ctx_size": int(ctx_size),
            "detector_device": "auto",
            "detector_model": det_key,
        },
        timeout_s=600.0,
    )
    out_text = data.get("text", "")
    pres = _piece_preservation_stats(data.get("pieces") or [])
    res: Dict[str, Any] = {
        "status": data.get("status", "ok"),
        "issues": data.get("issues", []),
        "strict_9b_skip_reason": data.get("strict_9b_skip_reason"),
        "preflight": data.get("preflight"),
        "escalated_model_id": data.get("escalated_model_id"),
        "word_count": data.get("word_count"),
        "humanized_text": out_text,
        "targeted_paragraphs": data.get("targeted_paragraphs") or [],
        "modified_paragraphs": data.get("modified_paragraphs") or [],
        "already_passing": bool(data.get("already_passing", False)),
        "detector_model_used": data.get("detector_model_used"),
        "detector_device_used": data.get("detector_device_used"),
        "before": _summarize_mesmer(data.get("mesmer_before"), compact=bool(compact), source_text=text),
        "after": _summarize_mesmer(data.get("mesmer_after"), compact=False, source_text=out_text),
        **pres,
        "avg_tps": data.get("avg_tps", 0.0),
        "seconds": data.get("seconds", 0.0),
    }
    if data.get("mesmer_after_strict_9b") is not None:
        res["after_strict_9b"] = _summarize_mesmer(
            data.get("mesmer_after_strict_9b"), compact=False, source_text=out_text
        )
        res["strict_9b_device_used"] = data.get("strict_9b_device_used")
    return res


async def exec_humanize_presentation(
    items: List[Dict[str, Any]],
    mode: str = "humanize_verify",
    candidates: int = 2,
    detector_model: str = "4b",
    rewrite_titles: bool = False,
    clean_punctuation: bool = True,
    min_bullet_words: int = 6,
    score_before: bool = True,
    auto_reroll: bool = True,
    target_human_prob: float = 0.80,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    compact: bool = True,
    ctx_size: int = 4096,
    min_words: Optional[int] = None,
    max_words: Optional[int] = None,
    target_words: Optional[int] = None,
    word_count_mode: str = "flexible",
    count_scope: str = "all",
    model_id: Optional[str] = None,
    strict_preservation: bool = True,
    locked_terms: Optional[List[str]] = None,
    reading_level: str = "default",
    acceptance_policy: str = "primary_only",
    rewrite_scope: str = "all",
    assignment_safe: bool = False,
    consensus_gate: bool = False,
    cross_model_escalation: bool = False,
) -> Dict[str, Any]:
    if not isinstance(items, list) or not items:
        raise ValueError("Presentation 'items' must be a non-empty list of {id, kind, text} objects.")

    m = (mode or "humanize_verify").strip().lower()
    worker_mode = "humanize_only" if m in ("humanize_fast", "humanize_only", "fast") else "humanize_verify"
    best_of = 1 if worker_mode == "humanize_only" else max(1, min(6, int(candidates)))
    det_key = _normalize_detector_model(detector_model)

    data = await run_engine_action(
        "humanize_presentation",
        {
            "min_words": min_words,
            "max_words": max_words,
            "target_words": target_words,
            "word_count_mode": word_count_mode,
            "count_scope": count_scope,
            "model_id": model_id,
            "strict_preservation": strict_preservation,
            "locked_terms": locked_terms,
            "reading_level": reading_level,
            "acceptance_policy": acceptance_policy,
            "rewrite_scope": rewrite_scope,
            "assignment_safe": assignment_safe,
            "consensus_gate": consensus_gate,
            "cross_model_escalation": cross_model_escalation,
            "items": items,
            "mode": worker_mode,
            "best_of": best_of,
            "score_before": bool(score_before) and worker_mode == "humanize_verify",
            "auto_reroll": bool(auto_reroll) and worker_mode == "humanize_verify",
            "target_human_prob": float(target_human_prob),
            "rewrite_titles": bool(rewrite_titles),
            "clean_punctuation": bool(clean_punctuation),
            "preserve_quotes": bool(preserve_quotes),
            "preserve_citations": bool(preserve_citations),
            "min_bullet_words": max(2, int(min_bullet_words)),
            "ctx_size": int(ctx_size),
            "detector_device": "auto",
            "detector_model": det_key,
        },
        timeout_s=900.0,
    )

    raw_items = data.get("items") or []
    out_items: List[Dict[str, Any]] = []
    text_map: Dict[str, str] = {}
    rewritten_count = 0
    skipped_count = 0
    missing_numbers_total = 0
    missing_urls_total = 0
    missing_quotes_total = 0
    missing_citations_total = 0

    for it in raw_items:
        miss_num = it.get("missing_numbers") or []
        miss_url = it.get("missing_urls") or []
        miss_q = it.get("missing_quotes") or []
        miss_c = it.get("missing_citations") or []
        missing_numbers_total += len(miss_num) + len(it.get("added_numbers") or [])
        missing_urls_total += len(miss_url)
        missing_quotes_total += len(miss_q)
        missing_citations_total += len(miss_c)
        if it.get("skipped_reason"):
            skipped_count += 1
        elif it.get("changed"):
            rewritten_count += 1
        item_id = str(it.get("id", ""))
        h_text = it.get("humanized_text", "")
        text_map[item_id] = h_text
        row: Dict[str, Any] = {
            "id": item_id,
            "kind": it.get("kind"),
            "humanized_text": h_text,
            "changed": bool(it.get("changed")),
            "skipped_reason": it.get("skipped_reason"),
            "words_in": it.get("words_in", 0),
            "words_out": it.get("words_out", 0),
            "numbers_preserved": len(miss_num) == 0 and not it.get("added_numbers"),
            "urls_preserved": len(miss_url) == 0,
            "quotes_preserved": len(miss_q) == 0,
            "citations_preserved": len(miss_c) == 0,
            "mesmer_human": it.get("mesmer_human"),
        }
        if not compact:
            row["original_text"] = it.get("original_text", "")
            row["missing_numbers"] = miss_num
            row["missing_urls"] = miss_url
            row["missing_quotes"] = miss_q
            row["missing_citations"] = miss_c
        out_items.append(row)

    return {
        "status": data.get("status", "ok"),
        "issues": data.get("issues", []),
        "word_count": data.get("word_count"),
        "strict_9b_skip_reason": data.get("strict_9b_skip_reason"),
        "preflight": data.get("preflight"),
        "escalated_model_id": data.get("escalated_model_id"),
        "strict_9b_device_used": data.get("strict_9b_device_used"),
        "after_strict_9b": _summarize_mesmer(data.get("mesmer_after_strict_9b")),
        "items": out_items,
        "text_map": text_map,
        "summary": {
            "total_items": len(out_items),
            "rewritten_count": rewritten_count,
            "skipped_count": skipped_count,
            "rerolled_slots": data.get("rerolled_slots", 0),
            "rerolled_improved": data.get("rerolled_improved", 0),
            "all_numbers_preserved": missing_numbers_total == 0,
            "all_urls_preserved": missing_urls_total == 0,
            "all_quotes_preserved": missing_quotes_total == 0,
            "all_citations_preserved": missing_citations_total == 0,
            "missing_numbers_count": missing_numbers_total,
            "missing_urls_count": missing_urls_total,
            "missing_quotes_count": missing_quotes_total,
            "missing_citations_count": missing_citations_total,
        },
        "mode": "humanize_fast" if worker_mode == "humanize_only" else "humanize_verify",
        "detector_model_used": data.get("detector_model_used"),
        "detector_device_used": data.get("detector_device_used"),
        "before": _summarize_mesmer(data.get("mesmer_before"), max_flagged=15, compact=bool(compact)),
        "after": _summarize_mesmer(data.get("mesmer_after"), max_flagged=15, compact=False),
        "slides_before": _summarize_mesmer(
            data.get("mesmer_slides_before"), max_flagged=12, compact=bool(compact)
        ),
        "slides_after": _summarize_mesmer(data.get("mesmer_slides_after"), max_flagged=12, compact=False),
        "notes_before": _summarize_mesmer(
            data.get("mesmer_notes_before"), max_flagged=12, compact=bool(compact)
        ),
        "notes_after": _summarize_mesmer(data.get("mesmer_notes_after"), max_flagged=12, compact=False),
        "avg_tps": data.get("avg_tps", 0.0),
        "seconds": data.get("seconds", 0.0),
    }


async def exec_detect_text(
    text: str,
    detector_model: str = "4b",
    include_paragraphs: bool = False,
) -> Dict[str, Any]:
    if not text or not text.strip():
        raise ValueError("Input text cannot be empty.")
    det_key = _normalize_detector_model(detector_model)
    data = await run_engine_action(
        "detect_text",
        {
            "text": text,
            "detector_device": "auto",
            "detector_model": det_key,
        },
        timeout_s=300.0,
    )
    summary = _summarize_mesmer(
        data.get("mesmer"),
        max_flagged=25,
        compact=False,
        source_text=text,
        include_paragraphs=bool(include_paragraphs),
    )
    return {
        "status": data.get("status", "ok"),
        "verdict": summary.get("verdict") if summary else None,
        "human_prob": summary.get("human_prob") if summary else None,
        "ai_prob": summary.get("ai_prob") if summary else None,
        "ai_edited_prob": summary.get("ai_edited_prob") if summary else None,
        "detector_model_used": data.get("detector_model_used", det_key),
        "device_used": data.get("device_used"),
        "seconds": data.get("seconds", 0.0),
        "result": summary,
    }


async def exec_detect_batch(
    items: List[Dict[str, Any]],
    detector_model: str = "4b",
) -> Dict[str, Any]:
    if not isinstance(items, list) or not items:
        raise ValueError("'items' must be a non-empty list of {id, text} objects.")
    det_key = _normalize_detector_model(detector_model)
    data = await run_engine_action(
        "detect_batch",
        {
            "items": items,
            "detector_device": "auto",
            "detector_model": det_key,
        },
        timeout_s=300.0,
    )
    out_items = []
    for it in data.get("items") or []:
        if it.get("error"):
            out_items.append({"id": it.get("id"), "error": it["error"]})
            continue
        s = _summarize_mesmer(it.get("mesmer"), max_flagged=10, compact=False, source_text=it.get("text"))
        out_items.append(
            {
                "id": it.get("id"),
                "verdict": s.get("verdict") if s else None,
                "human_prob": s.get("human_prob") if s else None,
                "result": s,
            }
        )
    return {
        "items": out_items,
        "detector_model_used": data.get("detector_model_used", det_key),
        "device_used": data.get("device_used"),
        "seconds": data.get("seconds", 0.0),
    }


async def exec_humanize_docx_base64(
    filename: str,
    docx_base64: str,
    format_preset: str = "",
    clean_format: bool = True,
    strip_images: bool = False,
    verify: bool = True,
    candidates: int = 2,
    detector_model: str = "4b",
    auto_reroll: bool = True,
    target_human_prob: float = 0.82,
    max_rerolls: int = 2,
    preserve_quotes: bool = True,
    preserve_citations: bool = True,
    verify_strict: bool = False,
    compact: bool = True,
    ctx_size: int = 4096,
    min_words: Optional[int] = None,
    max_words: Optional[int] = None,
    target_words: Optional[int] = None,
    word_count_mode: str = "flexible",
    count_scope: str = "all",
    model_id: Optional[str] = None,
    strict_preservation: bool = True,
    locked_terms: Optional[List[str]] = None,
    reading_level: str = "default",
    acceptance_policy: str = "primary_only",
    rewrite_scope: str = "all",
    assignment_safe: bool = False,
    consensus_gate: bool = False,
    cross_model_escalation: bool = False,
    strip_page_breaks: bool = False,
) -> Dict[str, Any]:
    safe_name = Path(filename or "document.docx").name
    if not safe_name.lower().endswith(".docx"):
        safe_name += ".docx"
    raw_bytes = base64.b64decode(docx_base64)
    if not raw_bytes:
        raise ValueError("Decoded .docx payload is empty.")

    preset = DP.resolve_format_preset(format_preset or None, clean_format=bool(clean_format))
    det_key = _normalize_detector_model(detector_model)
    best_of = 1 if not verify else max(1, min(6, int(candidates)))

    with tempfile.TemporaryDirectory(prefix="las_mcp_docx_") as tmp:
        tmp_dir = Path(tmp)
        in_path = tmp_dir / safe_name
        out_dir = tmp_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        in_path.write_bytes(raw_bytes)

        data = await run_engine_action(
            "humanize_files",
            {
                "min_words": min_words,
                "max_words": max_words,
                "target_words": target_words,
                "word_count_mode": word_count_mode,
                "count_scope": count_scope,
                "model_id": model_id,
                "strict_preservation": strict_preservation,
                "locked_terms": locked_terms,
                "reading_level": reading_level,
                "acceptance_policy": acceptance_policy,
                "rewrite_scope": rewrite_scope,
                "assignment_safe": assignment_safe,
                "consensus_gate": consensus_gate,
                "cross_model_escalation": cross_model_escalation,
                "strip_page_breaks": strip_page_breaks,
                "paths": [str(in_path)],
                "mode": "humanize_verify" if verify else "humanize_only",
                "best_of": best_of,
                "score_before": bool(verify),
                "auto_reroll": bool(auto_reroll) and bool(verify),
                "target_human_prob": float(target_human_prob),
                "max_rerolls": max(0, min(4, int(max_rerolls))),
                "clean_format": preset != "preserve",
                "format_preset": preset,
                "strip_images": bool(strip_images),
                "preserve_quotes": bool(preserve_quotes),
                "preserve_citations": bool(preserve_citations),
                "verify_strict": bool(verify_strict) and bool(verify),
                "output_dir": str(out_dir),
                "ctx_size": int(ctx_size),
                "detector_device": "auto",
                "detector_model": det_key,
            },
            timeout_s=900.0,
        )

        files = data.get("files") or []
        if not files:
            raise RuntimeError("No output file produced by worker.")
        f = files[0]
        if f.get("error"):
            raise RuntimeError(f["error"])

        if not f.get("output"):
            return f
        out_path = Path(f["output"])
        out_b64 = base64.b64encode(out_path.read_bytes()).decode("ascii")
        pieces = f.get("pieces") or []
        pres = _piece_preservation_stats(pieces)

        res: Dict[str, Any] = {
            "status": f.get("status", "ok"),
            "issues": f.get("issues", []),
            "strict_9b_skip_reason": f.get("strict_9b_skip_reason"),
            "preflight": f.get("preflight"),
            "escalated_model_id": f.get("escalated_model_id"),
            "strict_9b_device_used": f.get("strict_9b_device_used"),
            "word_count": f.get("word_count"),
            "output_filename": out_path.name,
            "docx_base64": out_b64,
            "bytes": out_path.stat().st_size,
            "format_preset": f.get("format_preset", preset),
            "detector_model_used": f.get("detector_model_used"),
            "detector_device_used": f.get("detector_device_used"),
            "before_full": _summarize_mesmer(f.get("mesmer_before"), max_flagged=8, compact=bool(compact)),
            "after_full": _summarize_mesmer(
                f.get("mesmer_after"),
                max_flagged=12,
                compact=False,
                source_text=f.get("text"),
                blocks=f.get("blocks"),
                include_paragraphs=True,
            ),
            "before_prose": _summarize_mesmer(
                f.get("mesmer_prose_before"), max_flagged=8, compact=bool(compact)
            ),
            "after_prose": _summarize_mesmer(
                f.get("mesmer_prose_after"),
                max_flagged=12,
                compact=False,
                source_text=f.get("prose_text"),
            ),
            "rerolled_chunks": f.get("rerolled_chunks", 0),
            "rerolled_improved": f.get("rerolled_improved", 0),
            "reroll_rounds": f.get("reroll_rounds", 0),
            **pres,
            "xml_after": f.get("xml_after"),
            "seconds": f.get("seconds", data.get("seconds", 0.0)),
        }
        if f.get("mesmer_after_strict_9b") is not None:
            res["after_full_strict_9b"] = _summarize_mesmer(
                f.get("mesmer_after_strict_9b"), max_flagged=12, compact=False, blocks=f.get("blocks")
            )
        return res


async def exec_detect_docx_base64(
    filename: str,
    docx_base64: str,
    detector_model: str = "4b",
    include_paragraphs: bool = True,
) -> Dict[str, Any]:
    safe_name = Path(filename or "document.docx").name
    if not safe_name.lower().endswith(".docx"):
        safe_name += ".docx"
    raw_bytes = base64.b64decode(docx_base64)
    det_key = _normalize_detector_model(detector_model)

    with tempfile.TemporaryDirectory(prefix="las_mcp_scan_") as tmp:
        in_path = Path(tmp) / safe_name
        in_path.write_bytes(raw_bytes)
        data = await run_engine_action(
            "detect_files",
            {
                "paths": [str(in_path)],
                "detector_device": "auto",
                "detector_model": det_key,
            },
            timeout_s=300.0,
        )
        files = data.get("files") or []
        if not files:
            raise RuntimeError("No detection result returned.")
        f = files[0]
        if f.get("error"):
            raise RuntimeError(f["error"])
        full_sum = _summarize_mesmer(
            f.get("mesmer"),
            max_flagged=20,
            compact=False,
            source_text=f.get("text"),
            blocks=f.get("blocks"),
            include_paragraphs=bool(include_paragraphs),
        )
        prose_sum = _summarize_mesmer(
            f.get("mesmer_prose"),
            max_flagged=20,
            compact=False,
            source_text=f.get("prose_text"),
        )
        return {
            "filename": safe_name,
            "verdict": full_sum.get("verdict") if full_sum else None,
            "human_prob": full_sum.get("human_prob") if full_sum else None,
            "detector_model_used": f.get("detector_model_used", det_key),
            "device_used": f.get("device_used"),
            "full_document": full_sum,
            "prose_only": prose_sum,
            "seconds": f.get("seconds", data.get("seconds", 0.0)),
        }


def _start_vm_ssh_tunnel_supervisor(
    local_port: int, remote_port: int, ssh_host: str = ""
) -> None:
    """Keep a reverse SSH tunnel open so the Hyper-V VM always reaches this bridge."""
    ssh_exe = shutil.which("ssh") or r"C:\Windows\System32\OpenSSH\ssh.exe"
    if not ssh_exe or not Path(ssh_exe).exists():
        print("  VM Tunnel  : skipped (ssh.exe not found)")
        return

    def _cleanup() -> None:
        _TUNNEL_STOP.set()
        proc = _TUNNEL_PROC.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    atexit.register(_cleanup)

    def _loop() -> None:
        kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        cmd = [
            ssh_exe,
            "-N",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "ServerAliveInterval=20",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "ExitOnForwardFailure=yes",
            "-R",
            f"127.0.0.1:{remote_port}:127.0.0.1:{local_port}",
            ssh_host,
        ]
        while not _TUNNEL_STOP.is_set():
            try:
                proc = OwnedProcess(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **kwargs,
                )
                _TUNNEL_PROC["proc"] = proc
                proc.wait()
            except Exception:
                pass
            if not _TUNNEL_STOP.is_set():
                _TUNNEL_STOP.wait(5.0)

    t = threading.Thread(target=_loop, name="vm-ssh-tunnel", daemon=True)
    t.start()
    print(
        f"  VM Tunnel  : ssh -R 127.0.0.1:{remote_port} -> 127.0.0.1:{local_port} via {ssh_host} (auto-reconnect)"
    )


class BridgeASGIWrapper:
    """ASGI wrapper handling Bearer auth (except /health) + idle VRAM watchdog lifespan."""

    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token
        self.allowed_hosts = {"127.0.0.1:8765", "localhost:8765"}
        self.allowed_origins = {"http://127.0.0.1:8765", "http://localhost:8765"}
        self._watchdog_task: Optional[asyncio.Task] = None

    async def refresh_loop(self):
        while True:
            try:
                await asyncio.to_thread(refresh_telemetry)
            except Exception:
                pass
            await asyncio.sleep(3)

    async def _idle_watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(20.0)
            try:
                if not ACTIVE_JOB["running"] and QUEUE_WAITING == 0 and not GPU_LOCK.locked():
                    async with GPU_LOCK:
                        if not ACTIVE_JOB["running"] and QUEUE_WAITING == 0:
                            await asyncio.to_thread(GPU_MANAGER.idle_unload_if_expired_sync)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(f"[idle-watchdog] error: {exc}", file=sys.stderr)

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":

            async def _wrapped_receive():
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    self.refresher = asyncio.create_task(self.refresh_loop())
                    self._watchdog_task = asyncio.create_task(self._idle_watchdog_loop())
                elif msg["type"] == "lifespan.shutdown":
                    if self._watchdog_task is not None:
                        self._watchdog_task.cancel()
                        self.refresher.cancel()
                    try:
                        running = [j["task"] for j in protocol.JOBS.values() if not j["task"].done()]
                        for task in running:
                            task.cancel()
                        await asyncio.gather(*running, return_exceptions=True)
                        async with GPU_LOCK:
                            await asyncio.to_thread(GPU_MANAGER.stop_all_sync, False, False)
                    except Exception:
                        pass
                return msg

            await self.app(scope, _wrapped_receive, send)
            return

        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        pairs = scope.get("headers", [])
        headers = {k.lower(): v for k, v in pairs}
        host = headers.get(b"host", b"").decode("latin1").lower()
        origin = headers.get(b"origin", b"").decode("latin1").lower()
        if (
            host not in self.allowed_hosts
            or (origin and origin not in self.allowed_origins)
            or any(
                sum(k.lower() == key for k, v in pairs) > 1 for key in (b"host", b"origin", b"content-length")
            )
        ):
            return await JSONResponse({"error": "Invalid Host or Origin"}, 403)(scope, receive, send)
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            return await JSONResponse({"error": "Invalid body length"}, 413)(scope, receive, send)
        auth = headers.get(b"authorization", b"").decode("latin1").strip()
        api_key = headers.get(b"x-api-key", b"").decode("latin1").strip()

        provided = ""
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        elif api_key:
            provided = api_key

        if path != "/health" and (
            not provided or not hmac.compare_digest(provided.encode(), self.token.encode())
        ):
            resp = JSONResponse(
                {"error": "Unauthorized. Provide 'Authorization: Bearer <token>' header."},
                status_code=401,
            )
            await resp(scope, receive, send)
            return

        original = receive
        data = bytearray()
        while True:
            msg = await original()
            if msg["type"] == "http.disconnect":
                return
            data.extend(msg.get("body", b""))
            if len(data) > MAX_BODY_BYTES:
                return await JSONResponse({"error": "Body too large"}, 413)(scope, receive, send)
            if not msg.get("more_body"):
                break
        pending = True

        async def replay():
            nonlocal pending
            if pending:
                pending = False
                return dict(type="http.request", body=bytes(data), more_body=False)
            return await original()

        receive = replay
        raw_agent = (
            headers.get(b"x-agent-name", b"").decode("latin1").strip()
            or headers.get(b"x-client-source", b"").decode("latin1").strip()
            or headers.get(b"x-hermes-profile", b"").decode("latin1").strip()
        )
        ua = headers.get(b"user-agent", b"").decode("latin1").strip()
        transport = "MCP" if path.startswith("/mcp") else "REST"
        if raw_agent:
            source = raw_agent[:40]
        elif "python-urllib" in ua.lower():
            source = "Agent CLI"
        elif "httpx" in ua.lower() or path.startswith("/mcp"):
            source = "Hermes MCP"
        elif ua:
            source = ua.split("/")[0][:32]
        else:
            source = "Agent"

        ctx_token = _REQUEST_CTX.set({"source": source, "transport": transport})
        try:
            await self.app(scope, receive, send)
        finally:
            _REQUEST_CTX.reset(ctx_token)


def build_app(cfg: Dict[str, Any]) -> Any:
    default_det = cfg.get("default_detector", "4b")
    default_cands = int(cfg.get("default_candidates", 2))
    default_ctx = int(cfg.get("default_ctx_size", 4096))
    GPU_MANAGER.idle_unload_seconds = max(
        60, int(cfg.get("idle_unload_seconds", DEFAULT_IDLE_UNLOAD_SECONDS))
    )

    mcp = MCPServer(
        name="local_humanizer",
        title="Local AI Studio v2 (Humanizer-12B + Mesmer 4B/9B)",
        instructions=(
            "Offline GPU humanization and neural AI-detection service running on the user's Windows PC (RTX 4070 Ti SUPER). "
            "Models auto-start on demand and auto-unload after idle inactivity (no start/stop calls needed). "
            "Use humanize_text for single essays/reports, humanize_batch & detect_batch for multi-item assignments in one pass, "
            "surgical_reroll to fix only flagged/weak paragraphs while leaving passing paragraphs untouched, "
            "humanize_presentation for slide decks via lightweight JSON, and detect_ai_text for fast (~0.2s warm CUDA) checks."
        ),
        version=BRIDGE_VERSION,
    )

    @mcp.tool(
        name="humanize_text",
        description=(
            "Rewrite AI-drafted text, essays, paragraphs, or Markdown on GPU using Humanizer-12B Q6_K. "
            "Auto-starts models on demand and auto-unloads when idle. Automatically locks verbatim direct quotes "
            "(preserve_quotes=True), academic parenthetical citations (preserve_citations=True), numbers, URLs, headings, "
            "code, math, and tables; strips em-dashes before Mesmer scoring (clean_punctuation=True); and runs closed-loop "
            "auto-rerolls until hitting target_human_prob (default 0.82). Set verify_strict=True to also run a final Mesmer 9B "
            "check in the same call. compact=True (default) omits verbose before.flagged_sentences to save 60-75% context tokens."
        ),
    )
    async def tool_humanize_text(
        text: str,
        mode: str = "humanize_verify",
        candidates: int = default_cands,
        detector_model: str = default_det,
        auto_reroll: bool = True,
        target_human_prob: float = 0.82,
        max_rerolls: int = 2,
        preserve_quotes: bool = True,
        preserve_citations: bool = True,
        clean_punctuation: bool = True,
        verify_strict: bool = False,
        compact: bool = True,
        min_words: Optional[int] = None,
        max_words: Optional[int] = None,
        target_words: Optional[int] = None,
        word_count_mode: str = "flexible",
        count_scope: str = "all",
        model_id: Optional[str] = None,
        strict_preservation: bool = True,
        locked_terms: Optional[List[str]] = None,
        reading_level: str = "default",
        acceptance_policy: str = "primary_only",
        rewrite_scope: str = "all",
        assignment_safe: bool = False,
        consensus_gate: bool = False,
        cross_model_escalation: bool = False,
    ) -> Dict[str, Any]:
        return await exec_humanize_text(
            min_words=min_words,
            max_words=max_words,
            target_words=target_words,
            word_count_mode=word_count_mode,
            count_scope=count_scope,
            model_id=model_id,
            strict_preservation=strict_preservation,
            locked_terms=locked_terms,
            reading_level=reading_level,
            acceptance_policy=acceptance_policy,
            rewrite_scope=rewrite_scope,
            assignment_safe=assignment_safe,
            consensus_gate=consensus_gate,
            cross_model_escalation=cross_model_escalation,
            text=text,
            mode=mode,
            candidates=candidates,
            detector_model=detector_model,
            auto_reroll=auto_reroll,
            target_human_prob=target_human_prob,
            max_rerolls=max_rerolls,
            preserve_quotes=preserve_quotes,
            preserve_citations=preserve_citations,
            clean_punctuation=clean_punctuation,
            verify_strict=verify_strict,
            compact=compact,
            ctx_size=default_ctx,
        )

    @mcp.tool(
        name="humanize_batch",
        description=(
            "Batch-humanize multiple independent texts in ONE GPU generation pass + ONE Mesmer verification pass. "
            "Pass items=[{id, text}, ...] (e.g., multiple discussion replies, reflections, or annotated bibliography entries). "
            "Supports quote/citation locking, punctuation cleanup, closed-loop auto-reroll to target_human_prob, and optional verify_strict 9B."
        ),
    )
    async def tool_humanize_batch(
        items: List[Dict[str, Any]],
        mode: str = "humanize_verify",
        candidates: int = default_cands,
        detector_model: str = default_det,
        auto_reroll: bool = True,
        target_human_prob: float = 0.82,
        max_rerolls: int = 2,
        preserve_quotes: bool = True,
        preserve_citations: bool = True,
        clean_punctuation: bool = True,
        verify_strict: bool = False,
        compact: bool = True,
        min_words: Optional[int] = None,
        max_words: Optional[int] = None,
        target_words: Optional[int] = None,
        word_count_mode: str = "flexible",
        count_scope: str = "all",
        model_id: Optional[str] = None,
        strict_preservation: bool = True,
        locked_terms: Optional[List[str]] = None,
        reading_level: str = "default",
        acceptance_policy: str = "primary_only",
        rewrite_scope: str = "all",
        assignment_safe: bool = False,
        consensus_gate: bool = False,
        cross_model_escalation: bool = False,
    ) -> Dict[str, Any]:
        return await exec_humanize_batch(
            min_words=min_words,
            max_words=max_words,
            target_words=target_words,
            word_count_mode=word_count_mode,
            count_scope=count_scope,
            model_id=model_id,
            strict_preservation=strict_preservation,
            locked_terms=locked_terms,
            reading_level=reading_level,
            acceptance_policy=acceptance_policy,
            rewrite_scope=rewrite_scope,
            assignment_safe=assignment_safe,
            consensus_gate=consensus_gate,
            cross_model_escalation=cross_model_escalation,
            items=items,
            mode=mode,
            candidates=candidates,
            detector_model=detector_model,
            auto_reroll=auto_reroll,
            target_human_prob=target_human_prob,
            max_rerolls=max_rerolls,
            preserve_quotes=preserve_quotes,
            preserve_citations=preserve_citations,
            clean_punctuation=clean_punctuation,
            verify_strict=verify_strict,
            compact=compact,
            ctx_size=default_ctx,
        )

    @mcp.tool(
        name="surgical_reroll",
        description=(
            "Re-humanize ONLY specified paragraph indices (0-based non-empty paragraphs) — or auto-detect the worst/flagged "
            "paragraphs when target_paragraphs is omitted — while keeping all other paragraphs 100% byte-for-byte untouched. "
            "Re-scores the full stitched document in one call. Ideal for fixing a 1-2 paragraph dip in a long essay."
        ),
    )
    async def tool_surgical_reroll(
        text: str,
        target_paragraphs: Optional[List[int]] = None,
        target_human_prob: float = 0.82,
        candidates: int = 3,
        max_rerolls: int = 2,
        detector_model: str = default_det,
        preserve_quotes: bool = True,
        preserve_citations: bool = True,
        clean_punctuation: bool = True,
        verify_strict: bool = False,
        compact: bool = True,
        min_words: Optional[int] = None,
        max_words: Optional[int] = None,
        target_words: Optional[int] = None,
        word_count_mode: str = "flexible",
        count_scope: str = "all",
        model_id: Optional[str] = None,
        strict_preservation: bool = True,
        locked_terms: Optional[List[str]] = None,
        reading_level: str = "default",
        acceptance_policy: str = "primary_only",
        rewrite_scope: str = "all",
        assignment_safe: bool = False,
        consensus_gate: bool = False,
        cross_model_escalation: bool = False,
    ) -> Dict[str, Any]:
        return await exec_surgical_reroll(
            min_words=min_words,
            max_words=max_words,
            target_words=target_words,
            word_count_mode=word_count_mode,
            count_scope=count_scope,
            model_id=model_id,
            strict_preservation=strict_preservation,
            locked_terms=locked_terms,
            reading_level=reading_level,
            acceptance_policy=acceptance_policy,
            rewrite_scope=rewrite_scope,
            assignment_safe=assignment_safe,
            consensus_gate=consensus_gate,
            cross_model_escalation=cross_model_escalation,
            text=text,
            target_paragraphs=target_paragraphs,
            target_human_prob=target_human_prob,
            candidates=candidates,
            max_rerolls=max_rerolls,
            detector_model=detector_model,
            preserve_quotes=preserve_quotes,
            preserve_citations=preserve_citations,
            clean_punctuation=clean_punctuation,
            verify_strict=verify_strict,
            compact=compact,
            ctx_size=default_ctx,
        )

    @mcp.tool(
        name="humanize_presentation",
        description=(
            "Batch-humanize presentation text slots in one GPU pass without uploading a .pptx file. "
            "Pass items as a list of {id, kind, text, max_words?, rewrite?} where kind is 'bullet', 'body', 'notes', or 'title'. "
            "Includes slide length budgets, quote/citation locking, em-dash cleanup, and auto-reroll on stubborn slots."
        ),
    )
    async def tool_humanize_presentation(
        items: List[Dict[str, Any]],
        mode: str = "humanize_verify",
        candidates: int = default_cands,
        detector_model: str = default_det,
        rewrite_titles: bool = False,
        clean_punctuation: bool = True,
        min_bullet_words: int = 6,
        auto_reroll: bool = True,
        target_human_prob: float = 0.80,
        preserve_quotes: bool = True,
        preserve_citations: bool = True,
        compact: bool = True,
        min_words: Optional[int] = None,
        max_words: Optional[int] = None,
        target_words: Optional[int] = None,
        word_count_mode: str = "flexible",
        count_scope: str = "all",
        model_id: Optional[str] = None,
        strict_preservation: bool = True,
        locked_terms: Optional[List[str]] = None,
        reading_level: str = "default",
        acceptance_policy: str = "primary_only",
        rewrite_scope: str = "all",
        assignment_safe: bool = False,
        consensus_gate: bool = False,
        cross_model_escalation: bool = False,
    ) -> Dict[str, Any]:
        return await exec_humanize_presentation(
            min_words=min_words,
            max_words=max_words,
            target_words=target_words,
            word_count_mode=word_count_mode,
            count_scope=count_scope,
            model_id=model_id,
            strict_preservation=strict_preservation,
            locked_terms=locked_terms,
            reading_level=reading_level,
            acceptance_policy=acceptance_policy,
            rewrite_scope=rewrite_scope,
            assignment_safe=assignment_safe,
            consensus_gate=consensus_gate,
            cross_model_escalation=cross_model_escalation,
            items=items,
            mode=mode,
            candidates=candidates,
            detector_model=detector_model,
            rewrite_titles=rewrite_titles,
            clean_punctuation=clean_punctuation,
            min_bullet_words=min_bullet_words,
            auto_reroll=auto_reroll,
            target_human_prob=target_human_prob,
            preserve_quotes=preserve_quotes,
            preserve_citations=preserve_citations,
            compact=compact,
            ctx_size=default_ctx,
        )

    @mcp.tool(
        name="detect_ai_text",
        description=(
            "Scan text with local Mesmer neural AI detector ('4b' ~0.2s warm CUDA, or '9b' highest accuracy). "
            "Returns verdict, probabilities, flagged_sentences (+ flagged_sentences_total), and whenever human_prob < 0.85 "
            "automatically includes top_suspect_sentences and worst_paragraphs so you immediately see what dragged the score down."
        ),
    )
    async def tool_detect_ai_text(
        text: str,
        detector_model: str = default_det,
        include_paragraphs: bool = False,
    ) -> Dict[str, Any]:
        return await exec_detect_text(
            text=text,
            detector_model=detector_model,
            include_paragraphs=include_paragraphs,
        )

    @mcp.tool(
        name="detect_batch",
        description=(
            "Scan multiple independent texts in ONE Mesmer GPU pass. Pass items=[{id, text}, ...] and get verdict, "
            "human_prob, flagged_sentences, and top_suspect_sentences per item."
        ),
    )
    async def tool_detect_batch(
        items: List[Dict[str, Any]],
        detector_model: str = default_det,
    ) -> Dict[str, Any]:
        return await exec_detect_batch(items=items, detector_model=detector_model)

    @mcp.tool(
        name="humanize_docx_base64",
        description=(
            "Humanize a Word (.docx) document sent as base64 (tip: on the VM, prefer humanizer-cli / humanizer_client.py "
            "so base64 never touches LLM tokens). format_preset options: 'preserve' (keep all styling), 'strip_ai' (default when "
            "clean_format=True: remove AI borders/shading/colors/em-dashes WITHOUT breaking MLA/APA fonts, double-spacing, or indents), "
            "'mla' (enforce Times New Roman 12pt, 1\" margins, 2.0 spacing, 0.5\" indents), 'apa', or 'clean' (Calibri 11pt reset)."
        ),
    )
    async def tool_humanize_docx_base64(
        filename: str,
        docx_base64: str,
        format_preset: str = "",
        clean_format: bool = True,
        strip_images: bool = False,
        verify: bool = True,
        candidates: int = default_cands,
        detector_model: str = default_det,
        auto_reroll: bool = True,
        target_human_prob: float = 0.82,
        max_rerolls: int = 2,
        preserve_quotes: bool = True,
        preserve_citations: bool = True,
        verify_strict: bool = False,
        compact: bool = True,
        min_words: Optional[int] = None,
        max_words: Optional[int] = None,
        target_words: Optional[int] = None,
        word_count_mode: str = "flexible",
        count_scope: str = "all",
        model_id: Optional[str] = None,
        strict_preservation: bool = True,
        locked_terms: Optional[List[str]] = None,
        reading_level: str = "default",
        acceptance_policy: str = "primary_only",
        rewrite_scope: str = "all",
        assignment_safe: bool = False,
        consensus_gate: bool = False,
        cross_model_escalation: bool = False,
        strip_page_breaks: bool = False,
    ) -> Dict[str, Any]:
        return await exec_humanize_docx_base64(
            min_words=min_words,
            max_words=max_words,
            target_words=target_words,
            word_count_mode=word_count_mode,
            count_scope=count_scope,
            model_id=model_id,
            strict_preservation=strict_preservation,
            locked_terms=locked_terms,
            reading_level=reading_level,
            acceptance_policy=acceptance_policy,
            rewrite_scope=rewrite_scope,
            assignment_safe=assignment_safe,
            consensus_gate=consensus_gate,
            cross_model_escalation=cross_model_escalation,
            strip_page_breaks=strip_page_breaks,
            filename=filename,
            docx_base64=docx_base64,
            format_preset=format_preset,
            clean_format=clean_format,
            strip_images=strip_images,
            verify=verify,
            candidates=candidates,
            detector_model=detector_model,
            auto_reroll=auto_reroll,
            target_human_prob=target_human_prob,
            max_rerolls=max_rerolls,
            preserve_quotes=preserve_quotes,
            preserve_citations=preserve_citations,
            verify_strict=verify_strict,
            compact=compact,
            ctx_size=default_ctx,
        )

    @mcp.tool(
        name="detect_docx_base64",
        description=(
            "Run local Mesmer 4B or 9B AI detection on a Word (.docx) file sent as base64. "
            "Returns full_document and prose_only scores, flagged_sentences, top_suspect_sentences, and worst_paragraphs."
        ),
    )
    async def tool_detect_docx_base64(
        filename: str,
        docx_base64: str,
        detector_model: str = default_det,
        include_paragraphs: bool = True,
    ) -> Dict[str, Any]:
        return await exec_detect_docx_base64(
            filename=filename,
            docx_base64=docx_base64,
            detector_model=detector_model,
            include_paragraphs=include_paragraphs,
        )

    @mcp.tool(
        name="start_humanizer_studio",
        description=(
            "Optional manual pre-warm for Humanizer-12B (:8080) or launching the desktop GUI. "
            "Note: humanize_* and detect_* now auto-start models on demand and auto-unload when idle, "
            "so you normally do NOT need to call start/stop manually."
        ),
    )
    async def tool_start_humanizer_studio(
        ctx_size: int = default_ctx,
        launch_gui: bool = False,
        model_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await exec_start_humanizer_studio(ctx_size=ctx_size, launch_gui=launch_gui, model_id=model_id)

    @mcp.tool(
        name="stop_humanizer_studio",
        description=(
            "Manually unload Humanizer-12B and persistent Mesmer worker immediately to free all GPU VRAM. "
            "(Also happens automatically after idle_unload_seconds of inactivity.)"
        ),
    )
    async def tool_stop_humanizer_studio(close_gui: bool = False) -> Dict[str, Any]:
        return await exec_stop_humanizer_studio(close_gui=close_gui)

    # ---------- Companion REST Endpoints (same port & Bearer auth) ----------
    @mcp.custom_route("/health", methods=["GET"])
    async def route_health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "service": "local-ai-studio-bridge",
                "version": BRIDGE_VERSION,
                "resident_gpu_model": GPU_MANAGER.resident_model_label(),
                "busy": ACTIVE_JOB["running"],
                "queue_depth": QUEUE_WAITING + (1 if ACTIVE_JOB["running"] else 0),
            }
        )

    @mcp.custom_route("/api/status", methods=["GET"])
    async def route_status(_request: Request) -> JSONResponse:
        return JSONResponse(get_studio_status())

    @mcp.custom_route("/api/studio/start", methods=["POST"])
    async def route_studio_start(request: Request) -> JSONResponse:
        try:
            body = await request.json() if await request.body() else {}
            res = await exec_start_humanizer_studio(
                ctx_size=int(body.get("ctx_size", default_ctx)),
                launch_gui=bool(body.get("launch_gui", False)),
                model_id=body.get("model_id"),
            )
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/studio/stop", methods=["POST"])
    async def route_studio_stop(request: Request) -> JSONResponse:
        try:
            body = await request.json() if await request.body() else {}
            res = await exec_stop_humanizer_studio(close_gui=bool(body.get("close_gui", False)))
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/humanize", methods=["POST"])
    async def route_humanize(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            res = await exec_humanize_text(
                min_words=body.get("min_words", None),
                max_words=body.get("max_words", None),
                target_words=body.get("target_words", None),
                word_count_mode=body.get("word_count_mode", "flexible"),
                count_scope=body.get("count_scope", "all"),
                model_id=body.get("model_id", None),
                strict_preservation=body.get("strict_preservation", True),
                locked_terms=body.get("locked_terms", None),
                reading_level=body.get("reading_level", "default"),
                acceptance_policy=body.get("acceptance_policy", "primary_only"),
                rewrite_scope=body.get("rewrite_scope", "all"),
                assignment_safe=body.get("assignment_safe", False),
                consensus_gate=body.get("consensus_gate", False),
                cross_model_escalation=body.get("cross_model_escalation", False),
                text=body.get("text", ""),
                mode=body.get("mode", "humanize_verify"),
                candidates=int(body.get("candidates", default_cands)),
                detector_model=body.get("detector_model", default_det),
                score_before=bool(body.get("score_before", True)),
                auto_reroll=bool(body.get("auto_reroll", True)),
                target_human_prob=float(body.get("target_human_prob", 0.82)),
                max_rerolls=int(body.get("max_rerolls", 2)),
                preserve_quotes=bool(body.get("preserve_quotes", True)),
                preserve_citations=bool(body.get("preserve_citations", True)),
                clean_punctuation=bool(body.get("clean_punctuation", True)),
                verify_strict=bool(body.get("verify_strict", False)),
                compact=bool(body.get("compact", True)),
                ctx_size=int(body.get("ctx_size", default_ctx)),
            )
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/humanize-batch", methods=["POST"])
    async def route_humanize_batch(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            res = await exec_humanize_batch(
                min_words=body.get("min_words", None),
                max_words=body.get("max_words", None),
                target_words=body.get("target_words", None),
                word_count_mode=body.get("word_count_mode", "flexible"),
                count_scope=body.get("count_scope", "all"),
                model_id=body.get("model_id", None),
                strict_preservation=body.get("strict_preservation", True),
                locked_terms=body.get("locked_terms", None),
                reading_level=body.get("reading_level", "default"),
                acceptance_policy=body.get("acceptance_policy", "primary_only"),
                rewrite_scope=body.get("rewrite_scope", "all"),
                assignment_safe=body.get("assignment_safe", False),
                consensus_gate=body.get("consensus_gate", False),
                cross_model_escalation=body.get("cross_model_escalation", False),
                items=body.get("items") or [],
                mode=body.get("mode", "humanize_verify"),
                candidates=int(body.get("candidates", default_cands)),
                detector_model=body.get("detector_model", default_det),
                score_before=bool(body.get("score_before", True)),
                auto_reroll=bool(body.get("auto_reroll", True)),
                target_human_prob=float(body.get("target_human_prob", 0.82)),
                max_rerolls=int(body.get("max_rerolls", 2)),
                preserve_quotes=bool(body.get("preserve_quotes", True)),
                preserve_citations=bool(body.get("preserve_citations", True)),
                clean_punctuation=bool(body.get("clean_punctuation", True)),
                verify_strict=bool(body.get("verify_strict", False)),
                compact=bool(body.get("compact", True)),
                ctx_size=int(body.get("ctx_size", default_ctx)),
            )
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/surgical-reroll", methods=["POST"])
    async def route_surgical_reroll(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            res = await exec_surgical_reroll(
                min_words=body.get("min_words", None),
                max_words=body.get("max_words", None),
                target_words=body.get("target_words", None),
                word_count_mode=body.get("word_count_mode", "flexible"),
                count_scope=body.get("count_scope", "all"),
                model_id=body.get("model_id", None),
                strict_preservation=body.get("strict_preservation", True),
                locked_terms=body.get("locked_terms", None),
                reading_level=body.get("reading_level", "default"),
                acceptance_policy=body.get("acceptance_policy", "primary_only"),
                rewrite_scope=body.get("rewrite_scope", "all"),
                assignment_safe=body.get("assignment_safe", False),
                consensus_gate=body.get("consensus_gate", False),
                cross_model_escalation=body.get("cross_model_escalation", False),
                text=body.get("text", ""),
                target_paragraphs=body.get("target_paragraphs"),
                target_human_prob=float(body.get("target_human_prob", 0.82)),
                candidates=int(body.get("candidates", 3)),
                max_rerolls=int(body.get("max_rerolls", 2)),
                detector_model=body.get("detector_model", default_det),
                preserve_quotes=bool(body.get("preserve_quotes", True)),
                preserve_citations=bool(body.get("preserve_citations", True)),
                clean_punctuation=bool(body.get("clean_punctuation", True)),
                verify_strict=bool(body.get("verify_strict", False)),
                compact=bool(body.get("compact", True)),
                ctx_size=int(body.get("ctx_size", default_ctx)),
            )
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/humanize-presentation", methods=["POST"])
    async def route_humanize_presentation(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            res = await exec_humanize_presentation(
                min_words=body.get("min_words", None),
                max_words=body.get("max_words", None),
                target_words=body.get("target_words", None),
                word_count_mode=body.get("word_count_mode", "flexible"),
                count_scope=body.get("count_scope", "all"),
                model_id=body.get("model_id", None),
                strict_preservation=body.get("strict_preservation", True),
                locked_terms=body.get("locked_terms", None),
                reading_level=body.get("reading_level", "default"),
                acceptance_policy=body.get("acceptance_policy", "primary_only"),
                rewrite_scope=body.get("rewrite_scope", "all"),
                assignment_safe=body.get("assignment_safe", False),
                consensus_gate=body.get("consensus_gate", False),
                cross_model_escalation=body.get("cross_model_escalation", False),
                items=body.get("items") or [],
                mode=body.get("mode", "humanize_verify"),
                candidates=int(body.get("candidates", default_cands)),
                detector_model=body.get("detector_model", default_det),
                rewrite_titles=bool(body.get("rewrite_titles", False)),
                clean_punctuation=bool(body.get("clean_punctuation", True)),
                min_bullet_words=int(body.get("min_bullet_words", 6)),
                score_before=bool(body.get("score_before", True)),
                auto_reroll=bool(body.get("auto_reroll", True)),
                target_human_prob=float(body.get("target_human_prob", 0.80)),
                preserve_quotes=bool(body.get("preserve_quotes", True)),
                preserve_citations=bool(body.get("preserve_citations", True)),
                compact=bool(body.get("compact", True)),
                ctx_size=int(body.get("ctx_size", default_ctx)),
            )
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/detect", methods=["POST"])
    async def route_detect(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            res = await exec_detect_text(
                text=body.get("text", ""),
                detector_model=body.get("detector_model", default_det),
                include_paragraphs=bool(body.get("include_paragraphs", False)),
            )
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/detect-batch", methods=["POST"])
    async def route_detect_batch(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            res = await exec_detect_batch(
                items=body.get("items") or [],
                detector_model=body.get("detector_model", default_det),
            )
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/humanize-docx", methods=["POST"])
    async def route_humanize_docx(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            res = await exec_humanize_docx_base64(
                min_words=body.get("min_words", None),
                max_words=body.get("max_words", None),
                target_words=body.get("target_words", None),
                word_count_mode=body.get("word_count_mode", "flexible"),
                count_scope=body.get("count_scope", "all"),
                model_id=body.get("model_id", None),
                strict_preservation=body.get("strict_preservation", True),
                locked_terms=body.get("locked_terms", None),
                reading_level=body.get("reading_level", "default"),
                acceptance_policy=body.get("acceptance_policy", "primary_only"),
                rewrite_scope=body.get("rewrite_scope", "all"),
                assignment_safe=body.get("assignment_safe", False),
                consensus_gate=body.get("consensus_gate", False),
                cross_model_escalation=body.get("cross_model_escalation", False),
                strip_page_breaks=body.get("strip_page_breaks", False),
                filename=body.get("filename", "document.docx"),
                docx_base64=body.get("docx_base64", ""),
                format_preset=str(body.get("format_preset", "") or ""),
                clean_format=bool(body.get("clean_format", True)),
                strip_images=bool(body.get("strip_images", False)),
                verify=bool(body.get("verify", True)),
                candidates=int(body.get("candidates", default_cands)),
                detector_model=body.get("detector_model", default_det),
                auto_reroll=bool(body.get("auto_reroll", True)),
                target_human_prob=float(body.get("target_human_prob", 0.82)),
                max_rerolls=int(body.get("max_rerolls", 2)),
                preserve_quotes=bool(body.get("preserve_quotes", True)),
                preserve_citations=bool(body.get("preserve_citations", True)),
                verify_strict=bool(body.get("verify_strict", False)),
                compact=bool(body.get("compact", True)),
                ctx_size=int(body.get("ctx_size", default_ctx)),
            )
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/detect-docx", methods=["POST"])
    async def route_detect_docx(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            res = await exec_detect_docx_base64(
                filename=body.get("filename", "document.docx"),
                docx_base64=body.get("docx_base64", ""),
                detector_model=body.get("detector_model", default_det),
                include_paragraphs=bool(body.get("include_paragraphs", True)),
            )
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    protocol.install(mcp, sys.modules[__name__])
    hosts = {
        f"{h}:{p}"
        for h in ("127.0.0.1", "localhost", cfg.get("host", "127.0.0.1"))
        for p in (cfg.get("port", 8765), cfg.get("vm_tunnel_remote_port", 18765))
    }
    origins = {"http://" + h for h in hosts} | {
        "http://tauri.localhost",
        "https://tauri.localhost",
        "tauri://localhost",
    }
    starlette_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=False,
        max_request_body_size=MAX_BODY_BYTES,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=list(hosts), allowed_origins=list(origins)
        ),
        host=str(cfg.get("host", "127.0.0.1")),
    )
    wrapper = BridgeASGIWrapper(starlette_app, token=str(cfg["token"]))
    wrapper.allowed_hosts = hosts
    wrapper.allowed_origins = origins
    return wrapper


def main() -> int:
    if sys.stdout is None:
        sys.stdout = open(BRIDGE_DIR / "bridge.stdout.log", "a", encoding="utf-8", buffering=1)
    if sys.stderr is None:
        sys.stderr = open(BRIDGE_DIR / "bridge.stderr.log", "a", encoding="utf-8", buffering=1)

    parser = argparse.ArgumentParser(description="Local AI Studio Tailscale MCP & REST Bridge v2")
    parser.add_argument("--host", default=None, help="Bind IP (defaults to host in bridge_config.json)")
    parser.add_argument("--port", type=int, default=None, help="TCP port (default: 8765)")
    parser.add_argument("--print-config", action="store_true", help="Print connection info and exit")
    args = parser.parse_args()

    cfg = load_or_create_config()
    host = args.host or cfg.get("host") or "127.0.0.1"
    port = args.port or int(cfg.get("port", DEFAULT_PORT))
    remote_tunnel_port = int(cfg.get("vm_tunnel_remote_port", DEFAULT_VM_TUNNEL_REMOTE_PORT))

    if args.print_config:
        print(
            json.dumps(
                {
                    "version": BRIDGE_VERSION,
                    "mcp_url": f"http://{host}:{port}/mcp",
                    "health_url": f"http://{host}:{port}/health",
                    "config_path": str(CONFIG_PATH),
                    "idle_unload_seconds": cfg.get("idle_unload_seconds", DEFAULT_IDLE_UNLOAD_SECONDS),
                    "vm_tunnel_remote_port": remote_tunnel_port,
                },
                indent=2,
            )
        )
        return 0

    atexit.register(lambda: GPU_MANAGER.stop_all_sync(False, False))

    print("=" * 68)
    print(f"  Local AI Studio — MCP & REST Bridge v{BRIDGE_VERSION}")
    print("=" * 68)
    print(f"  MCP URL     : http://{host}:{port}/mcp  (Streamable HTTP)")
    print(f"  Health URL  : http://{host}:{port}/health")
    print(f"  REST Base   : http://{host}:{port}/api/")
    print(f"  Idle Unload : {cfg.get('idle_unload_seconds', DEFAULT_IDLE_UNLOAD_SECONDS)}s")
    print(f"  Auth Token  : stored in {CONFIG_PATH}")
    vm_ssh_host = str(cfg.get("vm_ssh_host", "") or "").strip()
    if vm_ssh_host:
        _start_vm_ssh_tunnel_supervisor(local_port=port, remote_port=remote_tunnel_port, ssh_host=vm_ssh_host)
    print("=" * 68)

    cfg.update(host=host, port=port)
    app = build_app(cfg)
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
