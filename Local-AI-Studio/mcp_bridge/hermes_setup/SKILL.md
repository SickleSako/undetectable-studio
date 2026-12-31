---
name: local-studio
description: Run offline Studio rewrite and analysis jobs through the loopback bridge.
---

Check studio_status once. If unavailable, report offline. Submit one job with a unique idempotency_key and retain its job_id. Use rewrite or analyze with text, revise_sections with zero-based target_paragraphs, rewrite_batch with items, or rewrite_docx through a file-aware REST client. The stdio wrapper takes optional settings in options. The direct Hermes MCP tools take settings as named arguments.

Start with summary responses and at most two rerolls. Poll get_job with increasing delays from 5 to 30 seconds. Never resubmit on a read timeout with a different key. Stop polling at completed, cancelled, review_required or error. Use get_diagnostics only for specific issues, following next_cursor. Report unresolved checks without retry loops. Call cancel_job only for the retained job_id. Download DOCX bytes via authenticated GET /api/jobs/{job_id}/artifact. Do not print tokens or raw binary data.
