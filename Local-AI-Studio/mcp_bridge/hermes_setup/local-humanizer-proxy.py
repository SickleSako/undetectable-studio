#!/usr/bin/env python3
"""Always-on local resilience proxy for Local AI Studio MCP & REST Bridge on Ubuntu VM.

Listens permanently on 127.0.0.1:8765 so Hermes Agent (and all profiles) ALWAYS discover and
register every `local_humanizer` MCP tool even when the Windows GPU PC is asleep at startup.

Behavior:
  - When Windows bridge is ONLINE (via reverse SSH tunnel 127.0.0.1:18765): transparently proxies all HTTP & Streamable-HTTP MCP requests/responses
    and caches the real MCP `tools/list` schema to disk.
  - When Windows bridge is OFFLINE/ASLEEP:
      * GET /health -> 200 {"ok": true, "proxy": true, "windows_bridge_online": false}
      * POST /mcp initialize / notifications/initialized / ping / tools/list -> returns valid
        MCP JSON-RPC responses with the cached (or fallback) tool schemas.
      * POST /mcp tools/call -> returns a clean structured {"bridge_offline": true, ...} payload
        so agents know immediately to pause instead of hitting "not_found" or hanging.
      * The instant the Windows PC wakes up, the next tool call routes live with zero Hermes restart.
"""

from __future__ import annotations

import argparse
import hmac
import http.client
import json
import os
import re
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 8765
MAX_BODY_BYTES = 25 * 1024 * 1024
UPSTREAMS: List[Tuple[str, int]] = [
    ("127.0.0.1", 18765),
]
CACHE_PATH = Path.home() / ".cache" / "local-humanizer-proxy" / "tools_cache.json"
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
}

_CACHE_LOCK = threading.Lock()
_CACHED_TOOLS: Optional[List[Dict[str, Any]]] = None

REWRITE_OPTIONS = {
    "rewrite_scope": {"type": "string", "default": "all", "enum": ["all", "flagged_only"]},
    "assignment_safe": {"type": "boolean", "default": False},
    "consensus_gate": {"type": "boolean", "default": False},
    "cross_model_escalation": {"type": "boolean", "default": False},
    "min_words": {"type": "integer"},
    "max_words": {"type": "integer"},
    "target_words": {"type": "integer"},
    "word_count_mode": {"type": "string", "default": "flexible", "enum": ["flexible", "range", "exact"]},
    "count_scope": {"type": "string", "default": "all", "enum": ["all", "body_only"]},
    "model_id": {"type": "string"},
    "strict_preservation": {"type": "boolean", "default": True},
    "locked_terms": {"type": "array", "items": {"type": "string"}},
    "reading_level": {"type": "string", "default": "default"},
    "acceptance_policy": {"type": "string", "default": "primary_only", "enum": ["primary_only", "require_strict"]},
}

FALLBACK_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "humanize_text",
        "description": "Rewrite AI-drafted text/Markdown on Windows GPU (Humanizer-12B + Mesmer 4B/9B). Auto-starts models, locks quotes/citations, cleans punctuation, and auto-rerolls to target_human_prob.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **REWRITE_OPTIONS,
                "text": {"type": "string"},
                "mode": {"type": "string", "default": "humanize_verify"},
                "candidates": {"type": "integer", "default": 2},
                "detector_model": {"type": "string", "default": "4b"},
                "auto_reroll": {"type": "boolean", "default": True},
                "target_human_prob": {"type": "number", "default": 0.82},
                "max_rerolls": {"type": "integer", "default": 2},
                "preserve_quotes": {"type": "boolean", "default": True},
                "preserve_citations": {"type": "boolean", "default": True},
                "clean_punctuation": {"type": "boolean", "default": True},
                "verify_strict": {"type": "boolean", "default": False},
                "compact": {"type": "boolean", "default": True},
            },
            "required": ["text"],
        },
    },
    {
        "name": "humanize_batch",
        "description": "Batch-humanize multiple {id, text} items in one GPU generation + verification pass.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **REWRITE_OPTIONS,
                "items": {"type": "array", "items": {"type": "object"}},
                "mode": {"type": "string", "default": "humanize_verify"},
                "candidates": {"type": "integer", "default": 2},
                "detector_model": {"type": "string", "default": "4b"},
                "auto_reroll": {"type": "boolean", "default": True},
                "target_human_prob": {"type": "number", "default": 0.82},
                "max_rerolls": {"type": "integer", "default": 2},
                "preserve_quotes": {"type": "boolean", "default": True},
                "preserve_citations": {"type": "boolean", "default": True},
                "clean_punctuation": {"type": "boolean", "default": True},
                "verify_strict": {"type": "boolean", "default": False},
                "compact": {"type": "boolean", "default": True},
            },
            "required": ["items"],
        },
    },
    {
        "name": "surgical_reroll",
        "description": "Re-humanize ONLY specified (or auto-detected worst) paragraphs while leaving all other paragraphs untouched.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **REWRITE_OPTIONS,
                "text": {"type": "string"},
                "target_paragraphs": {"type": "array", "items": {"type": "integer"}},
                "target_human_prob": {"type": "number", "default": 0.82},
                "candidates": {"type": "integer", "default": 3},
                "max_rerolls": {"type": "integer", "default": 2},
                "detector_model": {"type": "string", "default": "4b"},
                "preserve_quotes": {"type": "boolean", "default": True},
                "preserve_citations": {"type": "boolean", "default": True},
                "clean_punctuation": {"type": "boolean", "default": True},
                "verify_strict": {"type": "boolean", "default": False},
                "compact": {"type": "boolean", "default": True},
            },
            "required": ["text"],
        },
    },
    {
        "name": "humanize_presentation",
        "description": "Batch-humanize presentation text slots ({id, kind, text}) in one GPU pass.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **REWRITE_OPTIONS,
                "items": {"type": "array", "items": {"type": "object"}},
                "mode": {"type": "string", "default": "humanize_verify"},
                "candidates": {"type": "integer", "default": 2},
                "detector_model": {"type": "string", "default": "4b"},
                "rewrite_titles": {"type": "boolean", "default": False},
                "clean_punctuation": {"type": "boolean", "default": True},
                "min_bullet_words": {"type": "integer", "default": 6},
                "auto_reroll": {"type": "boolean", "default": True},
                "target_human_prob": {"type": "number", "default": 0.80},
                "preserve_quotes": {"type": "boolean", "default": True},
                "preserve_citations": {"type": "boolean", "default": True},
                "compact": {"type": "boolean", "default": True},
            },
            "required": ["items"],
        },
    },
    {
        "name": "detect_ai_text",
        "description": "Scan text with Mesmer 4B (~0.2s warm CUDA) or 9B. Returns verdict, probabilities, flagged_sentences, top_suspect_sentences, and worst_paragraphs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "detector_model": {"type": "string", "default": "4b"},
                "include_paragraphs": {"type": "boolean", "default": False},
            },
            "required": ["text"],
        },
    },
    {
        "name": "detect_batch",
        "description": "Scan multiple {id, text} items in one Mesmer GPU pass.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"type": "object"}},
                "detector_model": {"type": "string", "default": "4b"},
            },
            "required": ["items"],
        },
    },
    {
        "name": "humanize_docx_base64",
        "description": "Humanize a Word (.docx) document sent as base64 with safe format_preset ('preserve'|'strip_ai'|'mla'|'apa'|'clean').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string"},
                "docx_base64": {"type": "string"},
                **REWRITE_OPTIONS,
                "strip_page_breaks": {"type": "boolean", "default": False},
                "format_preset": {"type": "string", "default": ""},
                "clean_format": {"type": "boolean", "default": True},
                "strip_images": {"type": "boolean", "default": False},
                "verify": {"type": "boolean", "default": True},
                "candidates": {"type": "integer", "default": 2},
                "detector_model": {"type": "string", "default": "4b"},
                "auto_reroll": {"type": "boolean", "default": True},
                "target_human_prob": {"type": "number", "default": 0.82},
                "max_rerolls": {"type": "integer", "default": 2},
                "preserve_quotes": {"type": "boolean", "default": True},
                "preserve_citations": {"type": "boolean", "default": True},
                "verify_strict": {"type": "boolean", "default": False},
                "compact": {"type": "boolean", "default": True},
            },
            "required": ["filename", "docx_base64"],
        },
    },
    {
        "name": "detect_docx_base64",
        "description": "Run local Mesmer 4B/9B AI detection on a .docx sent as base64.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string"},
                "docx_base64": {"type": "string"},
                "detector_model": {"type": "string", "default": "4b"},
                "include_paragraphs": {"type": "boolean", "default": True},
            },
            "required": ["filename", "docx_base64"],
        },
    },
    {
        "name": "studio_status",
        "description": "Check Windows GPU health, resident model, queue_depth, idle unload timer, and online status.",
        "inputSchema": {"type": "object", "properties": {"compact": {"type": "boolean", "default": True}}},
    },
    {
        "name": "start_humanizer_studio",
        "description": "Optional manual pre-warm for Humanizer-12B (:8080) or desktop GUI launch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ctx_size": {"type": "integer", "default": 4096},
                "model_id": {"type": "string"},
                "launch_gui": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "stop_humanizer_studio",
        "description": "Manually unload Humanizer-12B and Mesmer worker to free GPU VRAM immediately.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "close_gui": {"type": "boolean", "default": False},
            },
        },
    },
]


def _async_schemas():
    """Expose queue tools before the first successful upstream handshake."""
    for name, description in (
        ("submit_job", "Queue work and poll get_job with the returned job_id."),
        ("get_job", "Read job progress or its result."),
        ("cancel_job", "Cancel a job."),
        ("get_diagnostics", "Read a page of job diagnostics."),
    ):
        fields = {"job_id": {"type": "string"}}
        required = ["job_id"]
        if name == "submit_job":
            required = ["operation"]
            fields = {
                **REWRITE_OPTIONS,
                "idempotency_key": {"type": "string"},
                "text": {"type": "string"},
                "docx_base64": {"type": "string"},
                "response_level": {"type": "string", "default": "summary", "enum": ["summary", "diagnostic", "full"]},
                "max_rerolls": {"type": "integer", "default": 2},
                "best_of": {"type": "integer", "default": 2},
                "verify_strict": {"type": "boolean", "default": False},
                "target_human_prob": {"type": "number", "default": 0.82},
                "strip_images": {"type": "boolean", "default": False},
                "strip_page_breaks": {"type": "boolean", "default": False},
                "format_preset": {"type": "string", "default": "preserve"},
            }
            fields["operation"] = {
                "type": "string",
                "enum": ["rewrite", "analyze", "revise_sections", "rewrite_docx", "rewrite_batch"],
            }
            for key, typ in (
                ("items", "object"),
                ("detectors", "string"),
                ("target_paragraphs", "integer"),
            ):
                fields[key] = {"type": "array", "items": {"type": typ}}
        elif name == "get_diagnostics":
            fields.update(cursor={"type": "integer", "default": 0}, limit={"type": "integer", "default": 20})
        yield dict(
            name=name,
            description=description,
            inputSchema=dict(type="object", properties=fields, required=required),
        )


FALLBACK_TOOLS.extend(_async_schemas())


def _load_expected_token() -> str:
    tok = os.environ.get("LOCAL_HUMANIZER_TOKEN", "").strip()
    if tok:
        return tok
    for env_path in (Path.home() / ".hermes" / ".env",):
        if env_path.is_file():
            for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r"^\s*(?:export\s+)?LOCAL_HUMANIZER_TOKEN\s*=\s*(.+?)\s*$", line)
                if m:
                    return m.group(1).strip().strip("\"'")
    return ""


def _load_cached_tools() -> List[Dict[str, Any]]:
    global _CACHED_TOOLS
    with _CACHE_LOCK:
        if _CACHED_TOOLS is not None:
            return _CACHED_TOOLS
        try:
            if CACHE_PATH.is_file():
                data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
                if isinstance(data, list) and data:
                    names = {tool["name"] for tool in data}
                    _CACHED_TOOLS = data + [tool for tool in _async_schemas() if tool["name"] not in names]
                    return _CACHED_TOOLS
        except Exception:
            pass
        return FALLBACK_TOOLS


def _save_cached_tools(tools: List[Dict[str, Any]]) -> None:
    global _CACHED_TOOLS
    if not isinstance(tools, list) or not tools:
        return
    with _CACHE_LOCK:
        _CACHED_TOOLS = tools
        try:
            CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            CACHE_PATH.write_text(json.dumps(tools, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass


def _maybe_cache_tools_from_mcp_response(req_body: bytes, resp_body: bytes) -> None:
    try:
        req = json.loads(req_body.decode("utf-8", errors="replace"))
        if not isinstance(req, dict) or req.get("method") != "tools/list":
            return
        raw = resp_body.decode("utf-8", errors="replace")
        # Parse either direct JSON or SSE `data: {...}` line
        parsed = None
        if raw.lstrip().startswith("{"):
            parsed = json.loads(raw)
        else:
            for ln in raw.splitlines():
                if ln.startswith("data:"):
                    cand = ln[5:].strip()
                    if cand.startswith("{"):
                        parsed = json.loads(cand)
                        if isinstance(parsed, dict) and "result" in parsed:
                            break
        if isinstance(parsed, dict):
            tools = (parsed.get("result") or {}).get("tools")
            if isinstance(tools, list) and tools:
                _save_cached_tools(tools)
    except Exception:
        pass


def _probe_upstream(upstreams: List[Tuple[str, int]], timeout: float = 1.5) -> Optional[Tuple[str, int]]:
    for host, port in upstreams:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return host, port
        except OSError:
            continue
    return None


class TransmissionError(Exception):
    """The upstream might already be executing the request."""


def _proxy_once(
    host: str,
    port: int,
    method: str,
    path: str,
    headers: Dict[str, str],
    body: bytes,
    read_timeout: float = 960.0,
) -> Tuple[int, List[Tuple[str, str]], bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=read_timeout)
    try:
        # Use quick connect timeout (0.4s loopback / 0.9s Tailscale), then expand read timeout for long GPU jobs
        conn.timeout = 0.4 if host == "127.0.0.1" else 0.9
        conn.connect()
        if conn.sock is not None:
            conn.sock.settimeout(read_timeout)
        fwd_headers = {
            k: v for k, v in headers.items() if k.lower() not in HOP_BY_HOP and k.lower() != "host"
        }
        fwd_headers["Host"] = f"{host}:{port}"
        if body:
            fwd_headers["Content-Length"] = str(len(body))
        try:
            conn.request(method, path, body=body if body else None, headers=fwd_headers)
            resp = conn.getresponse()
            resp_body = resp.read()
        except Exception as exc:
            if method.upper() not in ("GET", "HEAD", "OPTIONS"):
                raise TransmissionError(
                    "Outcome unknown. Check the existing job or reuse its idempotency key."
                ) from exc
            raise
        resp_headers = [(k, v) for k, v in resp.getheaders() if k.lower() not in HOP_BY_HOP]
        return resp.status, resp_headers, resp_body
    finally:
        try:
            conn.close()
        except Exception:
            pass


class ResilienceProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstreams: List[Tuple[str, int]] = UPSTREAMS
    expected_token: str = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep systemd journal concise
        sys.stderr.write(f"[proxy] {self.command} {self.path} -> {fmt % args}\n")
        sys.stderr.flush()

    def _read_body(self) -> bytes:
        cl = self.headers.get("Content-Length", "0")
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]+", cl):
            raise ValueError("Expected a valid Content-Length")
        size = int(cl)
        if size > MAX_BODY_BYTES:
            raise OverflowError("Request body exceeds 25 MiB")
        return self.rfile.read(size) if size else b""

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        extra_headers: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        self.send_response(status)
        has_ct = False
        if extra_headers:
            for k, v in extra_headers:
                if k.lower() == "content-type":
                    has_ct = True
                if k.lower() not in HOP_BY_HOP:
                    self.send_header(k, v)
        if not has_ct and content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status: int, obj: Dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json", raw)

    def _send_mcp_rpc(self, payload: Dict[str, Any]) -> None:
        accept = (self.headers.get("Accept") or "").lower()
        raw_json = json.dumps(payload, ensure_ascii=False)
        if "text/event-stream" in accept:
            sse = f"event: message\ndata: {raw_json}\n\n".encode("utf-8")
            self._send_bytes(200, "text/event-stream; charset=utf-8", sse)
        else:
            self._send_bytes(200, "application/json", raw_json.encode("utf-8"))

    def _check_offline_auth(self) -> bool:
        if not self.expected_token:
            return True
        auth = (self.headers.get("Authorization") or "").strip()
        api_key = (self.headers.get("X-API-Key") or "").strip()
        provided = auth[7:].strip() if auth.lower().startswith("bearer ") else api_key
        return bool(provided and hmac.compare_digest(provided, self.expected_token))

    def _handle_offline_mcp(self, body: bytes) -> None:
        if not self._check_offline_auth():
            self._send_json(401, {"error": "Unauthorized. Provide 'Authorization: Bearer <token>' header."})
            return
        try:
            msg = json.loads(body.decode("utf-8")) if body else {}
        except Exception:
            self._send_json(400, {"error": "Invalid JSON-RPC payload"})
            return

        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}

        # Notifications have no id and expect 202 Accepted
        if req_id is None and method.startswith("notifications/"):
            self._send_bytes(202, "application/json", b"")
            return

        if method == "initialize":
            proto = params.get("protocolVersion") or "2025-03-26"
            self._send_mcp_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "local_humanizer", "version": "2.0.0-proxy-offline"},
                        "instructions": (
                            "Local AI Studio Windows GPU bridge is currently offline/asleep. "
                            "Tools remain registered automatically; once the Windows PC wakes up, calls route live."
                        ),
                    },
                }
            )
            return

        if method == "ping":
            self._send_mcp_rpc({"jsonrpc": "2.0", "id": req_id, "result": {}})
            return

        if method == "tools/list":
            self._send_mcp_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": _load_cached_tools()},
                }
            )
            return

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            if tool_name == "studio_status":
                res_obj = {
                    "bridge_offline": True,
                    "windows_bridge_online": False,
                    "proxy": True,
                    "warm_server_online": False,
                    "resident_gpu_model": "offline",
                    "busy": False,
                    "queue_depth": 0,
                    "message": "Windows GPU bridge (windows-gpu-host) is currently offline or asleep.",
                }
                self._send_mcp_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(res_obj)}],
                            "structuredContent": res_obj,
                            "isError": False,
                        },
                    }
                )
                return

            err_obj = {
                "bridge_offline": True,
                "windows_bridge_online": False,
                "tool": tool_name,
                "error": (
                    "Windows GPU bridge (windows-gpu-host) is currently offline or asleep. "
                    "Save your raw drafts to disk and ask the user to wake/start their Windows PC. "
                    "Do NOT submit unhumanized AI text."
                ),
            }
            self._send_mcp_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(err_obj)}],
                        "structuredContent": err_obj,
                        "isError": True,
                    },
                }
            )
            return

        self._send_mcp_rpc(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": f"Method '{method}' unavailable while Windows bridge is offline.",
                },
            }
        )

    def _forward_or_fallback(self) -> None:
        try:
            body = self._read_body()
        except (ValueError, OverflowError) as exc:
            self.close_connection = True
            self._send_json(413 if isinstance(exc, OverflowError) else 400, {"error": str(exc)})
            return
        req_headers = {k: v for k, v in self.headers.items()}
        path = self.path

        # Try upstreams in priority order (reverse SSH tunnel first, Tailscale direct second)
        last_err: Optional[Exception] = None
        for host, port in self.upstreams:
            try:
                status, resp_headers, resp_body = _proxy_once(
                    host, port, self.command, path, req_headers, body
                )
                if path == "/health" and status == 200:
                    try:
                        h = json.loads(resp_body.decode("utf-8", errors="replace"))
                        if isinstance(h, dict):
                            h["proxy"] = True
                            h["windows_bridge_online"] = True
                            h["upstream"] = f"{host}:{port}"
                            resp_body = json.dumps(h, ensure_ascii=False).encode("utf-8")
                            self._send_bytes(200, "application/json", resp_body)
                            return
                    except Exception:
                        pass
                if path.startswith("/mcp") and self.command == "POST" and status == 200:
                    _maybe_cache_tools_from_mcp_response(body, resp_body)
                ct = next(
                    (v for k, v in resp_headers if k.lower() == "content-type"), "application/octet-stream"
                )
                self._send_bytes(status, ct, resp_body, extra_headers=resp_headers)
                return
            except TransmissionError as exc:
                self._send_json(504, {"error": str(exc), "status": "timeout"})
                return
            except Exception as exc:
                last_err = exc
                continue

        # All upstreams unreachable (Windows PC is asleep/off)
        if path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "proxy": True,
                    "service": "local-humanizer-proxy",
                    "windows_bridge_online": False,
                    "detail": str(last_err) if last_err else "Windows bridge unreachable",
                },
            )
            return

        if path.startswith("/mcp"):
            if self.command == "POST":
                self._handle_offline_mcp(body)
                return
            if self.command == "DELETE":
                self._send_bytes(204, "application/json", b"")
                return
            self._send_json(503, {"bridge_offline": True, "windows_bridge_online": False})
            return

        if path == "/api/status":
            if not self._check_offline_auth():
                self._send_json(401, {"error": "Unauthorized."})
                return
            self._send_json(
                200,
                {
                    "bridge_offline": True,
                    "windows_bridge_online": False,
                    "proxy": True,
                    "warm_server_online": False,
                    "resident_gpu_model": "offline",
                    "busy": False,
                    "queue_depth": 0,
                    "message": "Windows GPU bridge is currently offline or asleep.",
                },
            )
            return

        self._send_json(
            503,
            {
                "bridge_offline": True,
                "windows_bridge_online": False,
                "error": "Windows GPU bridge (windows-gpu-host) is currently offline or asleep.",
            },
        )

    def do_GET(self) -> None:
        self._forward_or_fallback()

    def do_POST(self) -> None:
        self._forward_or_fallback()

    def do_DELETE(self) -> None:
        self._forward_or_fallback()


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> int:
    ap = argparse.ArgumentParser(description="Always-on resilience proxy for Local AI Studio MCP Bridge")
    ap.add_argument("--host", default=LISTEN_HOST)
    ap.add_argument("--port", type=int, default=LISTEN_PORT)
    ap.add_argument("--tunnel-port", type=int, default=18765)
    ap.add_argument("--tailscale-ip", default="")
    ap.add_argument("--tailscale-port", type=int, default=8765)
    args = ap.parse_args()

    upstreams: List[Tuple[str, int]] = [("127.0.0.1", int(args.tunnel_port))]
    if args.tailscale_ip:
        upstreams.append((str(args.tailscale_ip), int(args.tailscale_port)))

    ResilienceProxyHandler.upstreams = upstreams
    ResilienceProxyHandler.expected_token = _load_expected_token()

    srv = ReusableThreadingHTTPServer((args.host, int(args.port)), ResilienceProxyHandler)
    print(
        f"local-humanizer-proxy listening on http://{args.host}:{args.port} -> upstreams={upstreams}",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
