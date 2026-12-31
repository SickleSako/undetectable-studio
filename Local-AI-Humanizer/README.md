# Local AI Humanizer

Offline GPU-accelerated AI text rewriter powered by `jialinyyzz/humanizer` (`humanizer-12b-Q6_K.gguf`), `llama.cpp` CUDA (`b11335`), `sgaofen/humanizer-local-model` (`hz` Markdown/number guards), and automatic candidate verification against `Local-AI-Detector` (`Mesmer 4B INT8`).

## Files

- `humanize.cmd` / `humanize_text.py` — Standalone CLI + Python wrapper (`--file`, `--text`, stdin, `-o`, `--best-of 2`, `--json`). Automatically launches GPU `llama-server` if needed, checks numbers/URLs/copy-rate, selects the highest-`human` candidate with Mesmer 4B INT8, and reports any number drift.
- `Humanize Text.cmd` — Drag-and-drop a `.txt`/`.md` file onto it (writes `*_humanized.*`) or double-click to paste text interactively.
- `Start Humanizer Server.cmd` — Starts `llama-server` persistently on `http://127.0.0.1:8080` for repeated rewrites with zero reload delay.
- `hz.cmd` — Direct wrapper around upstream `humanizer.hz` (`--server http://127.0.0.1:8080`).

## Agent Skill Integration

The `local-humanizer` skill is installed for Codex, Claude Code, Antigravity/T3 Code, and `.agents/skills` so your coding/AI assistants can call `humanize.cmd --json` automatically.
