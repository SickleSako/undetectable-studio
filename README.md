# Local AI Studio

An offline Windows desktop application (**Tauri v2 — Rust + WebView2**) and hardened loopback **MCP bridge** combining local 12B GGUF neural humanizers (**Humanizer-12B Q6_K** and **Smaug-Humanizer 12B Q6_K**) with multi-detector AI verification (**Mesmer 4B / 9B INT8** + **Desklib Academic DeBERTa-v3-large**), factual/citation/word-budget preservation gates, and non-destructive `.docx` processing.

Everything runs **100% locally on your GPU** — no cloud APIs, no subscriptions, and no text ever leaves your machine.

![Local AI Studio OLED Workspace](docs/studio.png)

## Highlights

- **OLED-First Studio Workspace:** Side-by-side **Source** and **Draft** editors with Dark OLED, Light, and High-Contrast themes, Focus Mode, Web Worker **Word Diff**, **Sentence Heatmap**, and a **Sentence Inspector** with 3× alternative rerolls and one-click phrase locking.
- **Multi-Model Humanizer & Detector Switching:**
  - **Humanizers:** `Humanizer-12B Q6_K` (`humanizer-12b`) and `Smaug-Humanizer 12B Q6_K` (`smaug-humanizer-12b`, chat-instructed with reading-level control).
  - **Detectors:** `Mesmer 4B INT8` (`4b`, sentence-level heatmap), `Mesmer 9B INT8` (`9b`, optional strict acceptance gate), and `Desklib Academic v1.01` (`desklib`, DeBERTa-v3-large academic classifier).
- **Strict Preservation & Word-Budget Guardrails:** Automatically protects numbers/units, URLs, verbatim quotes, citations, and custom locked terms; enforces flexible, range, or exact word budgets (`all` or `body_only`, excluding `Works Cited` / `References`); executes transactional whole-document rerolls with unified candidate ranking.
- **Non-Destructive `.docx` & Batch Queue:** Drag-and-drop `.docx`, `.txt`, and `.md` files to scan or rewrite while preserving images and page breaks by default (`preserve`, `strip_ai`, `mla`, `apa`, `clean` presets), plus one-click **Humanize Flagged** and live visibility into agent jobs.
- **Hardened Loopback MCP Bridge (`127.0.0.1:8765`):** Bearer-authenticated HTTP + async job queue (`studio_status`, `submit_job`, `get_job`, `get_diagnostics`, `cancel_job`) with idempotency keys, GPU mutual exclusion, verified owned-PID cleanup, and a zero-timeout stdio MCP wrapper for **OpenBot**, **T3 Code**, **Claude Code**, and **Hermes**.

<details>
<summary>More screenshots (Models & Engine Drawer)</summary>

![Models & Settings](docs/models.png)

![Engine & MCP Drawer](docs/engine.png)

</details>

## Repository Layout

All three modules live side-by-side so relative paths work out of the box:

```text
local-ai-studio/
├── Local-AI-Studio/        # Tauri v2 Rust backend, modular OLED UI, Python worker, MCP bridge & tests
│   ├── src-tauri/          # Rust IPC commands, process supervision, atomic history, CSP
│   ├── ui/                 # Modular ES-module OLED frontend + Web Worker diff engine
│   ├── backend/            # Rewrite engine, ranking, validation, model registry, document analysis
│   ├── mcp_bridge/         # Loopback async HTTP/MCP bridge + stdio wrapper & CLI clients
│   ├── tests/              # 50-test Python regression suite
│   └── IPC_CONTRACT.md     # Full typed IPC & async MCP job contract
├── Local-AI-Humanizer/     # GGUF llama-server runner, prompt formatting, and DOCX processor
└── Local-AI-Detector/      # Mesmer 4B / 9B INT8 detector + Desklib Academic DeBERTa detector
```

## Live GPU A/B Benchmark (RTX 4070 Ti Super, 16 GB VRAM)

Academic paragraph with numbers (`142`, `2025`, `28.4%`), citation `(Smith, 2025)`, verbatim quote, locked term, word budget, and 1 reroll pass:

| Humanizer Model | Mesmer 4B Human % | Desklib Academic Human % | Preservation (Numbers / Quotes / Citations / Locked) |
|---|---:|---:|---|
| **Humanizer-12B Q6_K** (`humanizer-12b`) | `0.05% → 31.9%` | **`0.001% → 76.7%`** | 100% intact |
| **Smaug-Humanizer 12B Q6_K** (`smaug-humanizer-12b`) | **`0.05% → 41.5%`** | `0.001% → 27.0%` | 100% intact |

## Setup & Requirements

- **OS:** Windows 10/11 (x64) with WebView2 runtime
- **GPU:** NVIDIA CUDA GPU (12–16 GB VRAM recommended for Q6_K 12B models)
- **Toolchains:** Python 3.10+, Rust stable MSVC toolchain (to build the Tauri desktop app), and `llama-server.exe` (from [llama.cpp](https://github.com/ggml-org/llama.cpp) CUDA release) placed in `Local-AI-Humanizer/bin/`

### 1. Python Environment
Create a virtual environment at `Local-AI-Detector/.venv` with CUDA PyTorch + project dependencies (`python-docx`, `mcp`, `starlette`, `uvicorn`, etc.), plus Desklib's isolated `transformers`/`sentencepiece` dependencies listed in `Local-AI-Detector/requirements-desklib.txt`.

### 2. Download Local Models
Model weights are excluded from Git. Place downloaded weights in the expected paths (discovered automatically by `Local-AI-Studio/backend/model_registry.py`):

| Role | Model | Target Path |
|---|---|---|
| Humanizer (Default) | `jialinyyzz/humanizer` (`humanizer-12b-Q6_K.gguf`) | `Local-AI-Humanizer/model/humanizer-12b-Q6_K.gguf` |
| Humanizer (Chat) | `abacusai/Smaug-Humanizer-GGUF` (`Smaug-Humanizer-Q6_K.gguf`) | `Local-AI-Humanizer/model/Smaug-Humanizer-Q6_K.gguf` |
| Detector (Fast) | Mesmer 4B INT8 | `Local-AI-Detector/model/int8/` |
| Detector (Strict) | Mesmer 9B INT8 | `Local-AI-Detector/model-9b/int8/` |
| Detector (Academic) | `desklib/ai-text-detector-academic-v1.01` | `Local-AI-Detector/model-desklib-academic/` |

### 3. Build & Run the Desktop App
```powershell
cd Local-AI-Studio/src-tauri
cargo build --release
Copy-Item target\release\local-ai-studio.exe "..\Local AI Studio.exe" -Force
```

### 4. Start the Loopback MCP Bridge (for Agents)
```powershell
powershell -ExecutionPolicy Bypass -File Local-AI-Studio/mcp_bridge/Start-MCP-Bridge.ps1 -Background
```
The bridge binds strictly to `127.0.0.1:8765`, auto-generates a local bearer token in `Local-AI-Studio/mcp_bridge/bridge_config.json` (gitignored), and exposes the zero-timeout stdio MCP facade at `Local-AI-Studio/mcp_bridge/openbot_setup/openbot_mcp_stdio.py`.

## Verification
```powershell
# Python regression suite (50 tests)
Local-AI-Detector\.venv\Scripts\python.exe -m unittest discover -s Local-AI-Studio\tests -v

# Rust unit tests (4 tests)
cd Local-AI-Studio\src-tauri && cargo test
```

## License

[MIT](LICENSE)
