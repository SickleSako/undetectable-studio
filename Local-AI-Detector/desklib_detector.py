"""Desklib academic detector. Local files only, no remote code."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
deps = ROOT / ".venv" / "desklib_deps"
if deps.is_dir():
    sys.path.insert(0, str(deps))

import torch
from torch import nn
from transformers import AutoConfig, AutoModel, AutoTokenizer, PreTrainedModel


class DesklibAIDetectionModel(PreTrainedModel):
    def __init__(self, config):
        super().__init__(config)
        self.model = AutoModel.from_config(config)
        self.classifier = nn.Linear(config.hidden_size, 1)
        self.post_init()

    def forward(self, input_ids, attention_mask):
        hidden = self.model(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state
        mask = attention_mask.unsqueeze(-1).to(hidden.dtype)
        pooled = (hidden * mask).sum(1) / mask.sum(1).clamp_min(1)
        return {"logits": self.classifier(pooled)}


class Detector:
    def __init__(self, path=ROOT / "model-desklib-academic", device="cpu", **kwargs):
        if not (Path(path) / "model.safetensors").is_file():
            raise FileNotFoundError("Desklib Academic weights unavailable")
        config = AutoConfig.from_pretrained(path, local_files_only=True)
        self.tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
        self.model = (
            DesklibAIDetectionModel.from_pretrained(path, config=config, local_files_only=True)
            .to(device)
            .eval()
        )
        self.device = device
        self.limit = min(config.max_position_embeddings, 512)

    @torch.inference_mode()
    def analyze(self, text):
        if not text.strip():
            return dict(
                status="insufficient_text",
                verdict=None,
                probs=dict(human=None, ai=None, ai_edited=None),
                sentences=[],
                windows=[],
                flagged_fraction=None,
            )
        batch = self.tokenizer(
            text,
            max_length=self.limit,
            stride=96,
            truncation=True,
            padding=True,
            return_overflowing_tokens=True,
            return_offsets_mapping=True,
            return_tensors="pt",
        )
        scores = []
        total = weight = 0
        for ids, mask, offsets in zip(batch.input_ids, batch.attention_mask, batch.offset_mapping):
            logits = self.model(ids[None].to(self.device), mask[None].to(self.device))["logits"]
            score = logits.sigmoid().item()
            body = offsets[offsets[:, 1] > offsets[:, 0]]
            if not len(body):
                continue
            n = max(1, len(body) - (96 if scores else 0))
            total += score * n
            weight += n
            scores.append(dict(start=int(body[0, 0]), end=int(body[-1, 1]), ai_prob=score, owned_tokens=n))
        if not weight:
            return self.analyze("")
        ai = total / weight
        return dict(
            status="ok",
            verdict="ai" if ai >= 0.5 else "human",
            probs=dict(ai=ai, human=1 - ai, ai_edited=None),
            sentences=[],
            windows=scores,
            words=len(text.split()),
            flagged_fraction=None,
            coverage=dict(tokens=weight, windows=len(scores)),
        )
