import json
import os
from pathlib import Path
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
HUMANIZER_DIR = Path(os.getenv("STUDIO_HUMANIZER_DIR", ROOT / "Local-AI-Humanizer"))
DETECTOR_DIR = Path(os.getenv("STUDIO_DETECTOR_DIR", ROOT / "Local-AI-Detector"))
SMAUG = "smaug-humanizer-12b"
SMAUG_PROMPT = """Rewrite the AI-written text below so that it reads as if a person wrote it, in a person's own voice, wording and rhythm.

Keep every fact, number, name and quote. Keep the structure and the language of the text. Output only the rewritten text.

Text:
{text}"""


def registry():
    def entry(key, name, path, style, ctx, gb, cap):
        size = path.stat().st_size if path.is_file() else 0
        return dict(
            id=key,
            display_name=name,
            file_path=str(path),
            installed=size > 0,
            size_gb=round(size / 2**30, 3),
            prompt_style=style,
            default_ctx=ctx,
            recommended_vram_gb=gb,
            capabilities=cap,
        )

    root = HUMANIZER_DIR / "model"
    models = [
        entry(key, name, root / file, style, 4096, 12, ["rewrite", "sentence_reroll"])
        for key, name, file, style in [
            ("humanizer-12b", "Humanizer 12B", "humanizer-12b-Q6_K.gguf", "completion"),
            (SMAUG, "Smaug Humanizer 12B", "Smaug-Humanizer-Q6_K.gguf", "chat"),
        ]
    ]
    detectors = [
        entry(k, name, DETECTOR_DIR / path / "model.safetensors", "classifier", ctx, vram, cap)
        for k, name, path, ctx, vram, cap in [
            ("4b", "Mesmer 4B", "model/int8", 1024, 5, ["document", "sentences"]),
            ("9b", "Mesmer 9B", "model-9b/int8", 1024, 10, ["document", "sentences", "strict"]),
            ("desklib", "Desklib Academic", "model-desklib-academic", 512, 2, ["document", "windows"]),
        ]
    ]
    return dict(
        humanizers=models,
        detectors=detectors,
        default_model_id=next((m["id"] for m in models if m["installed"]), None),
    )


def resolve(model_id=None):
    reg = registry()
    key = model_id or reg["default_model_id"]
    for model in reg["humanizers"]:
        if model["id"] == key and model["installed"]:
            return model
    raise FileNotFoundError(f"Humanizer unavailable: {key}")


def matches(url, model):
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/v1/models", timeout=2) as r:
            ids = [m["id"] for m in json.load(r)["data"]]
        return len(ids) == 1 and Path(ids[0]).name == Path(model["file_path"]).name
    except (ValueError, KeyError, TypeError, OSError):
        return False
