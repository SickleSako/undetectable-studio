"""Loop-local async job registry. Never store credentials or submit arbitrary worker actions."""

import asyncio
import hashlib
import json
import time
import uuid
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from typing import Literal, Optional

OPERATIONS = {
    "rewrite": "humanize_text",
    "analyze": "detect_text",
    "revise_sections": "surgical_reroll",
    "rewrite_docx": "humanize_files",
    "rewrite_batch": "humanize_batch",
}
JOBS = {}
KEYS = {}


@contextmanager
def gpu_file():
    path = Path(__file__).resolve().parents[1] / "backend" / ".gpu.lock"
    with path.open("a+b") as fp:
        fp.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Desktop GPU is busy") from exc
        yield


class GPUJobExecutor:
    """A cancellation signal never implies the actual inference thread has exited."""

    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="studio-gpu")
        self.owner = None

    async def execute(self, manager, fn, timeout, job=None):
        event = threading.Event()
        manager.cancel_event = event
        self.owner = job

        def invoke():
            if manager.lease is None:
                lease = gpu_file()
                lease.__enter__()
                manager.lease = lease
            try:
                manager.checkpoint()
                return fn()
            finally:
                if not manager._is_mesmer_alive() and not manager.llama_managed:
                    manager.release_lease()

        future = asyncio.get_running_loop().run_in_executor(self.pool, invoke)
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as err:
            if job is not None:
                job["status"] = "cancelling"
                job["timed_out"] = isinstance(err, asyncio.TimeoutError)
            manager.interrupt()
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            await asyncio.to_thread(manager.stop_all_sync, False, False)
            if not future.cancelled():
                future.exception()
            raise
        finally:
            manager.cancel_event = None
            self.owner = None


EXECUTOR = GPUJobExecutor()


def breakdown(raw):
    rows = []
    for item in raw.get("items") or raw.get("files") or [raw]:
        ident = item.get("id") or item.get("name")
        for key, score in item.get("detectors", {}).items():
            rows.append(
                dict(
                    kind="detector",
                    id=ident,
                    detector=key,
                    **{k: score.get(k) for k in ("status", "device", "verdict", "probs", "reason")},
                )
            )
            for s in score.get("sentences", []):
                if s["label"] != "human":
                    rows.append(dict(kind="sentence", id=ident, detector=key, **s))
        for p in item.get("pieces", []):
            if p.get("issues"):
                rows.append(dict(kind="preservation", id=ident, piece=p))
        if item.get("issues"):
            rows.append(dict(kind="issues", id=ident, issues=item["issues"]))
    return rows


def compact(raw, level):
    if level == "full":
        return {k: v for k, v in raw.items() if k != "text_map" and k != "docx_base64"}
    result = {
        k: raw[k]
        for k in (
            "id",
            "status",
            "issues",
            "seconds",
            "word_count",
            "preflight",
            "escalated_model_id",
            "strict_9b_skip_reason",
            "strict_9b_device_used",
            "detector_model_used",
            "humanized_text",
            "output_filename",
            "artifact_id",
            "error",
        )
        if k in raw
    }
    if "text" in raw and "mesmer_after" in raw:
        if "output_filename" not in raw:
            result["text"] = raw["text"]
    if "items" in raw:
        result["items"] = [compact(item, level) for item in raw["items"]]
    score = raw.get("mesmer_after") or raw.get("mesmer") or {}
    result.update(verdict=score.get("verdict"), probs=score.get("probs"))
    if level == "diagnostic":
        result.update(
            statistics=raw.get("statistics"),
            detectors={
                k: {field: s.get(field) for field in ("device", "status", "probs", "verdict", "reason")}
                for k, s in raw.get("detectors", {}).items()
            },
        )
    return result


def install(mcp, bridge):
    from starlette.responses import JSONResponse, Response
    from starlette.requests import Request

    import base64
    import tempfile
    from model_registry import registry
    from validation import Budget

    def status(compact: bool = True):
        state = bridge.get_studio_status()
        if not compact:
            return state
        reg = registry()
        return dict(
            ready=bool(reg["default_model_id"]),
            busy=state["busy"],
            queue_depth=state["queue_depth"],
            loaded_models=[k for k in (bridge.GPU_MANAGER.llama_model, bridge.GPU_MANAGER.mesmer_model) if k],
            installed_models=[m["id"] for m in reg["humanizers"] + reg["detectors"] if m["installed"]],
        )

    async def process(job, op, req):
        token = bridge._ASYNC_JOB.set(job)
        try:
            if op == "rewrite_docx":
                data = base64.b64decode(req.pop("docx_base64"), validate=True)
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "input.docx"
                    path.write_bytes(data)
                    batch = await bridge.run_engine_action(
                        "humanize_files", dict(req, paths=[str(path)]), 900
                    )
                    raw = batch["files"][0]
                    if raw.get("error"):
                        raise RuntimeError(raw["error"])
                    output = raw.pop("output", None)
                    raw.pop("input", None)
                    if output:
                        job["artifact"] = Path(output).read_bytes()
                        raw.update(artifact_id=job["job_id"], output_filename=Path(output).name)
            else:
                raw = await bridge.run_engine_action(OPERATIONS[op], req, 900)
            rows = breakdown(raw)
            total = sum(row["kind"] == "sentence" for row in rows)
            job.update(
                result=dict(compact(raw, job["level"]), flagged_sentences_total=total),
                diagnostics=rows,
                status="review_required"
                if raw.get("status") in ("review_required", "insufficient_text", "unavailable")
                else "completed",
                percent=100,
            )
        except (Exception, asyncio.CancelledError) as exc:
            cancelled = (job["status"] == "cancelling" and not job.get("timed_out")) or isinstance(
                exc, asyncio.CancelledError
            )
            job.update(status="cancelled" if cancelled else "error", error=str(exc)[:500])
        finally:
            job.update(finished=time.time(), stage=job["status"])
            bridge._ASYNC_JOB.reset(token)

    async def submit_job(
        operation: Literal["rewrite", "analyze", "revise_sections", "rewrite_docx", "rewrite_batch"],
        text: Optional[str] = None,
        items: Optional[list[dict]] = None,
        docx_base64: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        response_level: Literal["summary", "diagnostic", "full"] = "summary",
        model_id: Optional[str] = None,
        detectors: Optional[list[str]] = None,
        locked_terms: Optional[list[str]] = None,
        min_words: Optional[int] = None,
        max_words: Optional[int] = None,
        target_words: Optional[int] = None,
        word_count_mode: Literal["flexible", "range", "exact"] = "flexible",
        count_scope: Literal["all", "body_only"] = "all",
        max_rerolls: int = 2,
        best_of: int = 2,
        strict_preservation: bool = True,
        verify_strict: bool = False,
        acceptance_policy: Literal["primary_only", "require_strict"] = "primary_only",
        reading_level: str = "default",
        target_paragraphs: Optional[list[int]] = None,
        target_human_prob: float = 0.82,
        strip_images: bool = False,
        strip_page_breaks: bool = False,
        format_preset: str = "preserve",
        rewrite_scope: Literal["all", "flagged_only"] = "all",
        assignment_safe: bool = False,
        consensus_gate: bool = False,
        cross_model_escalation: bool = False,
    ):
        """Queue once. Reuse the key for identical retries. Poll get_job."""
        req = {k: v for k, v in locals().items() if k in submit_job.__annotations__ and v is not None}
        for field in ("operation", "idempotency_key", "response_level"):
            req.pop(field, None)
        if operation not in OPERATIONS or response_level not in ("summary", "diagnostic", "full"):
            raise ValueError("Invalid operation or response_level")
        if not (
            docx_base64 if operation == "rewrite_docx" else items if operation == "rewrite_batch" else text
        ):
            raise ValueError("Missing operation input")
        if rewrite_scope not in ("all", "flagged_only"):
            raise ValueError("Invalid rewrite_scope")
        Budget.parse(req)
        req["max_rerolls"] = max(0, min(4, max_rerolls))
        digest = hashlib.sha256(
            json.dumps([operation, response_level, req], sort_keys=True).encode()
        ).hexdigest()
        if idempotency_key and idempotency_key in KEYS:
            job = JOBS[KEYS[idempotency_key]]
            if digest != job["digest"]:
                raise ValueError("Idempotency key already used for different input")
        else:
            while len(JOBS) >= 64:
                old = next((j for j in JOBS.values() if "finished" in j), None)
                if old is None:
                    raise ValueError("Queue full")
                JOBS.pop(old["job_id"])
                KEYS.pop(old["key"], None)
            job = dict(
                job_id=uuid.uuid4().hex,
                status="queued",
                stage="queued",
                percent=0,
                created=time.time(),
                level=response_level,
                digest=digest,
                key=idempotency_key,
            )
            JOBS[job["job_id"]] = job
            if idempotency_key:
                KEYS[idempotency_key] = job["job_id"]
            job["task"] = asyncio.create_task(process(job, operation, req))
        return dict(
            job_id=job["job_id"],
            status=job["status"],
            estimated_wait_s=bridge.get_studio_status()["queue_depth"] * 30,
        )

    def get_job(job_id: str):
        """Read job state and final result."""
        if job_id not in JOBS:
            return dict(error="Unknown job", job_id=job_id)
        job = JOBS[job_id]
        data = {k: job[k] for k in ("job_id", "status", "stage", "percent", "result", "error") if k in job}
        if EXECUTOR.owner is job:
            data.update(stage=bridge.ACTIVE_JOB["stage"], percent=bridge.ACTIVE_JOB["percent"])
        return dict(data, elapsed_s=round(job.get("finished", time.time()) - job["created"], 2))

    def get_diagnostics(job_id: str, cursor: int = 0, limit: int = 20):
        """Page through detector scores, flagged sentences and preservation issues."""
        if job_id not in JOBS:
            return dict(error="Unknown job", job_id=job_id)
        rows = JOBS[job_id].get("diagnostics", [])
        start = max(0, cursor)
        end = start + max(1, min(100, limit))
        return dict(entries=rows[start:end], total=len(rows), next_cursor=end if end < len(rows) else None)

    async def cancel_job(job_id: str):
        """Cancel only this queued or running job."""
        if job_id not in JOBS:
            return dict(error="Unknown job", job_id=job_id)
        job = JOBS[job_id]
        if not job["task"].done() and job["status"] != "cancelling":
            job["status"] = "cancelling"
            job["task"].cancel()
            if EXECUTOR.owner is not job:
                job.update(status="cancelled", stage="cancelled", finished=time.time())
        return dict(job_id=job_id, status=job["status"])

    for name, fn in (
        ("studio_status", status),
        ("submit_job", submit_job),
        ("get_job", get_job),
        ("get_diagnostics", get_diagnostics),
        ("cancel_job", cancel_job),
    ):
        mcp.tool(name=name)(fn)

    @mcp.custom_route("/api/models", methods=["GET"])
    async def models_route(request: Request):
        return JSONResponse(registry())

    @mcp.custom_route("/api/studio/status", methods=["GET"])
    async def status_route(request: Request):
        compact = request.query_params.get("compact", "true").lower() not in ("false", "0")
        return JSONResponse(status(compact=compact))

    @mcp.custom_route("/api/jobs", methods=["GET", "POST"])
    async def jobs_route(request: Request):
        if request.method == "GET":
            return JSONResponse({"jobs": [dict(job_id=k, status=j["status"]) for k, j in JOBS.items()]})
        try:
            req = await request.json()
            if request.headers.get("idempotency-key"):
                req.setdefault("idempotency_key", request.headers["idempotency-key"])
            return JSONResponse(await submit_job(**req), status_code=202)
        except (ValueError, TypeError, AttributeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/jobs/{job_id}", methods=["GET"])
    @mcp.custom_route("/api/jobs/{job_id}/{action}", methods=["GET", "POST"])
    async def job_route(request: Request):
        jid = request.path_params["job_id"]
        action = request.path_params.get("action", "")
        if jid not in JOBS:
            return JSONResponse({"error": "Unknown job"}, status_code=404)
        if request.method == "POST" and action == "cancel":
            return JSONResponse(await cancel_job(jid))
        if request.method == "GET":
            if action == "diagnostics":
                try:
                    return JSONResponse(
                        get_diagnostics(
                            jid,
                            int(request.query_params.get("cursor", 0)),
                            int(request.query_params.get("limit", 20)),
                        )
                    )
                except ValueError:
                    return JSONResponse({"error": "Invalid page"}, status_code=400)
            if action == "artifact" and "artifact" in JOBS[jid]:
                return Response(
                    JOBS[jid]["artifact"],
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            if not action:
                return JSONResponse(get_job(jid))
        return JSONResponse({"error": "Invalid operation"}, status_code=404)

    return submit_job, get_job, get_diagnostics, cancel_job
