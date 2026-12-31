# Hermes bridge

Run local-humanizer-proxy.py on the VM. It listens on 127.0.0.1 port 8765 and forwards to the Windows SSH reverse tunnel on VM loopback port 18765. Keep the existing LOCAL_HUMANIZER_TOKEN in the Hermes environment and merge hermes_config_snippet.yaml into the Hermes configuration. Keep credentials out of prompts and source control.

Ship document_io.py alongside humanizer_client.py and pptx_text_bridge.py. The latter needs python-pptx. The proxy caches tool discovery for offline startup. Explicit Tailscale forwarding requires a separately configured listener.

Use studio_status, submit_job and get_job as described in SKILL.md. REST clients can POST /api/jobs and GET /api/jobs/{job_id}, /diagnostics or /artifact beneath that job. POST /api/jobs/{job_id}/cancel stops that job. Use the same bearer header for all requests. Artifacts expire on eviction or bridge restart.

Legacy CLI exits are 0 for success, 3 for offline, 4 for validation or review, 5 for timeout and 1 for other failures. Outputs use unique names.
