# Local AI Studio (Tauri v2 Desktop App + Loopback MCP Bridge)

Native Windows desktop application (**Tauri v2 — Rust + WebView2**) combining offline neural humanization (**Humanizer-12B Q6_K** and **Smaug-Humanizer 12B Q6_K**), multi-detector verification (**Mesmer 4B / 9B INT8** + **Desklib Academic DeBERTa-v3-large**), factual/citation/word-budget preservation gates, and a hardened loopback MCP bridge (`127.0.0.1:8765`) for **OpenBot**, **T3 Code**, and **Hermes**.

## Launch
- **Windows Start Menu:** Search **Local AI Studio** (`Start Menu\Programs\Local AI Studio.lnk`).
- **Direct Executable:** `Local-AI-Studio/Local AI Studio.exe` (after building).

## Core Capabilities
- **OLED Studio Workspace:** Side-by-side **Source** and **Draft** editors with Dark OLED, Light, and High-Contrast themes, Focus Mode, inline **Word Diff** (Web Worker), **Sentence Heatmap**, and click-to-inspect **Sentence Inspector** with 3× alternative rerolls and one-click phrase locking.
- **Model & Detector Switcher:**
  - **Humanizers:** `Humanizer-12B Q6_K` (`humanizer-12b`) and `Smaug-Humanizer 12B Q6_K` (`smaug-humanizer-12b`).
  - **Detectors:** `Mesmer 4B INT8` (`4b`), `Mesmer 9B INT8` (`9b`, optional strict verification), and `Desklib Academic v1.01` (`desklib`, DeBERTa-v3-large).
- **Preservation & Word-Count Guardrails:** Protects numbers/units, URLs, verbatim quotes, citations, and custom locked terms; enforces flexible, range, or exact word budgets (`all` or `body_only`, excluding Works Cited / References); performs transactional whole-document rerolls with candidate ranking.
- **Batch Queue & Agent Jobs:** Drag-and-drop `.docx`, `.txt`, and `.md` files for safe non-destructive batch rewriting (preserving DOCX images and page breaks by default) or scanning, one-click **Humanize Flagged**, and live visibility into active OpenBot / Hermes agent jobs.
- **Library (Atomic Version History):** Crash-safe persisted run log (`history.json`) with search, filter, restore, and undo.
- **Engine Drawer & Process Ownership:** Live `nvidia-smi` telemetry, managed warm `llama-server.exe` controls, bridge VRAM unload/restart, and verified owned-PID inventory.
- **Loopback Async MCP Bridge (`127.0.0.1:8765`):** Bearer-authenticated HTTP + async job queue (`submit_job`, `get_job`, `get_diagnostics`, `cancel_job`, `studio_status`) with idempotency keys, GPU mutual exclusion, and zero-timeout stdio MCP wrapper at `mcp_bridge/openbot_setup/openbot_mcp_stdio.py`.

## Contracts & Tests
- **IPC Contract:** See `IPC_CONTRACT.md` for all 27 registered Tauri commands, worker payloads, event recovery, and async MCP job schemas.
- **Verification:**
  ```powershell
  ..\Local-AI-Detector\.venv\Scripts\python.exe -m unittest discover -s tests -v
  cd src-tauri; cargo test --offline
  ```

## Rebuild After Edits
```powershell
cd src-tauri
cargo build --release --offline
Copy-Item target\release\local-ai-studio.exe "..\Local AI Studio.exe" -Force
```
