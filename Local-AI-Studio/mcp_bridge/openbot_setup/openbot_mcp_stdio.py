"""Local stdio MCP facade. No network discovery, model loading or long-lived HTTP calls."""

import json
from pathlib import Path
import urllib.request
from typing import Literal, Optional
from mcp.server.mcpserver import MCPServer

server = MCPServer(name="studio")
CONFIG = Path(__file__).resolve().parents[1] / "bridge_config.json"


def call(route, data=None):
    cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    token = cfg.get("token") or cfg["api_token"]
    req = urllib.request.Request(
        "http://127.0.0.1:" + str(int(cfg.get("port", 8765))) + "/api/" + route,
        data=json.dumps(data).encode() if data is not None else None,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "X-Agent-Name": "OpenBot",
        },
    )

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(
        req, timeout=10
    ) as res:
        return json.load(res)


def path(job_id):
    if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
        raise ValueError("Invalid job_id")
    return "jobs/" + job_id


@server.tool()
def studio_status(compact: bool = True) -> dict:
    """Check readiness and queue depth."""
    return call(f"studio/status?compact={str(compact).lower()}")


@server.tool()
def submit_job(
    operation: Literal["rewrite", "analyze", "revise_sections", "rewrite_docx", "rewrite_batch"],
    idempotency_key: str,
    text: Optional[str] = None,
    options: Optional[dict] = None,
    rewrite_scope: Optional[Literal["all", "flagged_only"]] = None,
    assignment_safe: Optional[bool] = None,
    consensus_gate: Optional[bool] = None,
    cross_model_escalation: Optional[bool] = None,
) -> dict:
    """Queue once. Put items, docx_base64 or rewrite settings in options."""
    payload = dict(options or {}, operation=operation, idempotency_key=idempotency_key)
    settings = dict(rewrite_scope=rewrite_scope, assignment_safe=assignment_safe,
                    consensus_gate=consensus_gate, cross_model_escalation=cross_model_escalation)
    payload.update({k: v for k, v in settings.items() if v is not None})
    if text is not None:
        payload["text"] = text
    return call("jobs", payload)


@server.tool()
def get_job(job_id: str) -> dict:
    """Read progress or the compact final result."""
    return call(path(job_id))


@server.tool()
def get_diagnostics(job_id: str, cursor: int = 0, limit: int = 20) -> dict:
    """Fetch one page of flagged sentences and checks."""
    return call(path(job_id) + f"/diagnostics?cursor={cursor}&limit={limit}")


@server.tool()
def cancel_job(job_id: str) -> dict:
    """Cancel the specified job."""
    return call(path(job_id) + "/cancel", {})


if __name__ == "__main__":
    import asyncio

    asyncio.run(server.run_stdio_async())
