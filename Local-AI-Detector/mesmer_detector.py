"""Mesmer AI Detector: is a text human-written, AI-written, or human text that an AI edited?

Standalone inference for mesmertech/mesmer-ai-detector-4b and -9b (torch, tokenizers, safetensors, emoji, numpy).

    from mesmer_detector import Detector
    det = Detector.from_pretrained("mesmertech/mesmer-ai-detector-4b")   # or a local folder; int8=True for the 8-bit weights
    det.analyze("Some text ...")      # verdict + probabilities + per-sentence labels; any length (scored in windows)
    det.predict(["text", ...])        # np.ndarray [N, 3] = p(human), p(ai), p(ai_edited) from the first 1,023 tokens

    python mesmer_detector.py --model mesmertech/mesmer-ai-detector-4b --file essay.txt

The model is a Qwen3.5 text tower with a document head (last token) and a sentence head. On a CUDA GPU it uses the
flash-linear-attention kernels if `fla-core` is installed, else (and on CPU) pure-torch kernels.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

LABELS = ("human", "ai", "ai_edited")

# ------------------------------------------------------------------------------------------------------ text normalization
# Lowercase, collapse whitespace, demojize, drop a <think> block and a chat-style first paragraph ("Sure", "Here", ...),
# remove invisible characters, fold fullwidth/math letters and Cyrillic/Greek look-alikes inside Latin text.
_BOILERPLATE_STARTS = ("Sure", "Here", "Abstract", "Title", "I'm happy to help", "Certainly")
_INVISIBLE_EXTRA = [0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0, *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)]
_HOMOGLYPHS = {
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "ѕ": "s", "і": "i", "ј": "j", "ԁ": "d",
    "ԛ": "q", "ԝ": "w", "һ": "h", "ӏ": "l", "ү": "y", "ɡ": "g",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T", "Х": "X", "У": "Y",
    "Ѕ": "S", "І": "I", "Ј": "J", "Һ": "H", "Ү": "Y", "Ӏ": "I", "Ԁ": "D", "Ԛ": "Q", "Ԝ": "W",
    "α": "a", "ε": "e", "ο": "o", "ν": "v", "ρ": "p", "ι": "i", "υ": "u", "κ": "k",
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T",
    "Υ": "Y", "Χ": "X",
    "օ": "o", "ս": "u", "ı": "i", "ɑ": "a",
}
_HOMOGLYPH_RE = re.compile("[" + "".join(_HOMOGLYPHS) + "]")
_WORD_RE = re.compile(r"\w+")
_TABLE: dict | None = None


def _char_table() -> dict:
    global _TABLE
    if _TABLE is None:
        t = {c: None for c in range(sys.maxunicode + 1) if unicodedata.category(chr(c)) == "Cf"}
        t.update({c: None for c in _INVISIBLE_EXTRA})
        t[0x2800] = " "
        for c in [*range(0xFF01, 0xFF5F), *range(0x1D400, 0x1D800)]:
            folded = unicodedata.normalize("NFKC", chr(c))
            if folded != chr(c) and folded.isascii():
                t[c] = folded
        _TABLE = t
    return _TABLE


def _is_latin(ch: str) -> bool:
    return ch.isalpha() and ord(ch) < 0x250


def _mostly_latin(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    other = sum(1 for c in letters if not _is_latin(c) and c not in _HOMOGLYPHS)
    return other < 0.1 * max(1, len(letters))


def _map_homoglyphs(text: str, mostly_latin: bool | None = None) -> str:
    if not _HOMOGLYPH_RE.search(text):
        return text
    latin = _mostly_latin(text) if mostly_latin is None else mostly_latin

    def fix(m):
        w = m.group(0)
        if not _HOMOGLYPH_RE.search(w) or any(c.isalpha() and not _is_latin(c) and c not in _HOMOGLYPHS for c in w):
            return w
        if latin or any(_is_latin(c) for c in w):
            return "".join(_HOMOGLYPHS.get(c, c) for c in w)
        return w

    return _WORD_RE.sub(fix, text)


def _remove_ai_header(text: str) -> str:
    import emoji

    paragraphs = [p for p in text.split("\n") if p.strip()]
    if not paragraphs:
        return text
    first = emoji.replace_emoji(re.sub(r"^[^a-zA-Z0-9]*", "", paragraphs[0]), "")
    if first.startswith(_BOILERPLATE_STARTS) and len(paragraphs) > 1:
        text = "\n".join(paragraphs[1:])
    return text


def normalize_text(text: str) -> str:
    import emoji

    text = emoji.demojize(unicodedata.normalize("NFC", text or ""))
    text = _map_homoglyphs(text.translate(_char_table()))
    if "</think>" in text:
        text = text.split("</think>")[1].strip()
    return re.sub(r"\s+", " ", _remove_ai_header(text).lower()).strip()


# ------------------------------------------------------------------------------------------------ sentences ("units")
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’-]*")
_BOUNDARY = re.compile(r"(?<=[.!?…])[\"'”’)\]]*\s+|\n+")


def _nwords(t: str) -> int:
    return len(_WORD.findall(t))


def split_units(text: str) -> list[tuple[int, int]]:
    """(start, end) char spans: sentences, lines and list items; fragments under 3 words join the previous unit."""
    cuts = [0] + [m.end() for m in _BOUNDARY.finditer(text)] + [len(text)]
    spans = []
    for a, b in zip(cuts, cuts[1:]):
        seg = text[a:b]
        if not seg.strip():
            continue
        a2 = a + len(seg) - len(seg.lstrip())
        b2 = a + len(seg.rstrip())
        if spans and _nwords(text[a2:b2]) < 3 and "\n\n" not in text[spans[-1][1]:a2]:
            spans[-1] = (spans[-1][0], b2)
        else:
            spans.append((a2, b2))
    if len(spans) > 1 and _nwords(text[spans[0][0]:spans[0][1]]) < 3:
        spans[1] = (spans[0][0], spans[1][1])
        spans = spans[1:]
    return spans


def _kept_from(text: str) -> int:
    """Offset where normalization starts keeping text (after a </think> block / a chat-style first paragraph)."""
    import emoji

    keep = 0
    if "</think>" in text:
        keep = text.index("</think>") + len("</think>")
    rest = text[keep:]
    lines = [(m.start(), m.end()) for m in re.finditer(r"[^\n]+", rest) if rest[m.start():m.end()].strip()]
    if len(lines) > 1:
        a, b = lines[0]
        first = emoji.demojize(unicodedata.normalize("NFC", rest[a:b]))
        first = _map_homoglyphs(first.translate(_char_table()))
        first = emoji.replace_emoji(re.sub(r"^[^a-zA-Z0-9]*", "", first.strip()), "")
        if first.startswith(_BOILERPLATE_STARTS):
            keep += b
    return keep


def normalize_units(text: str, spans: list[tuple[int, int]]) -> list[str]:
    """normalize_text applied unit by unit ('' where the document-level rules drop the unit)."""
    import emoji

    text = text or ""
    keep = _kept_from(text)
    latin = _mostly_latin(emoji.demojize(unicodedata.normalize("NFC", text)).translate(_char_table()))
    out = []
    for a, b in spans:
        a = max(a, keep)
        if a >= b:
            out.append("")
            continue
        s = emoji.demojize(unicodedata.normalize("NFC", text[a:b]))
        s = _map_homoglyphs(s.translate(_char_table()), latin)
        out.append(re.sub(r"\s+", " ", s.lower()).strip())
    return out


# ------------------------------------------------------------------------------------------------------------ batching
def _pad_len(n: int, multiple: int) -> int:
    return -(-n // multiple) * multiple


def _microbatches(idx: np.ndarray, lengths: np.ndarray, tokens_per_mb: int, pad_to: int) -> list[np.ndarray]:
    """Length-sorted micro-batches with (count x padded length) <= tokens_per_mb (min padding + per-batch overhead)."""
    idx = idx[np.argsort(-lengths[idx], kind="stable")]
    n = len(idx)
    if n > 512:
        mbs, start = [], 0
        while start < n:
            k = max(1, tokens_per_mb // _pad_len(int(lengths[idx[start]]), pad_to))
            mbs.append(idx[start:start + k])
            start += k
        return mbs
    width = np.array([_pad_len(int(x), pad_to) for x in lengths[idx]])
    cost = np.full(n + 1, np.inf)
    cost[0], prev = 0.0, np.zeros(n + 1, dtype=np.int64)
    for i in range(n):
        for k in range(1, min(max(1, tokens_per_mb // width[i]), n - i) + 1):
            c = cost[i] + k * width[i] + 1024
            if c < cost[i + k]:
                cost[i + k], prev[i + k] = c, i
    cuts, j = [], n
    while j > 0:
        cuts.append((prev[j], j))
        j = prev[j]
    return [idx[a:b] for a, b in reversed(cuts)]


def _collate(ids_list, pad_id: int, pad_to: int, device):
    lens = np.fromiter((len(x) for x in ids_list), dtype=np.int64, count=len(ids_list))
    arr = np.full((len(ids_list), _pad_len(int(lens.max()), pad_to)), pad_id, dtype=np.int64)
    for i, x in enumerate(ids_list):
        arr[i, :len(x)] = x
    return torch.from_numpy(arr).to(device), torch.from_numpy(lens).to(device)


def _softmax(x: np.ndarray) -> np.ndarray:
    e = np.exp(x - x.max(-1, keepdims=True))
    return e / e.sum(-1, keepdims=True)


# ------------------------------------------------------------------------------------------------------------- kernels
def _l2norm(x, dim=-1, eps=1e-6):
    return x * torch.rsqrt((x * x).sum(dim=dim, keepdim=True) + eps)


def torch_chunk_gated_delta_rule(query, key, value, g, beta, chunk_size=64, use_qk_l2norm_in_kernel=False, **_):
    """Pure-torch gated delta rule (from transformers' Qwen3.5, Apache-2.0), no initial/final state."""
    initial_dtype = query.dtype
    b, t, _, kd = key.shape
    nv, vd = value.shape[-2:]
    query, key, value, beta, g = [x.transpose(1, 2).to(torch.float32, memory_format=torch.contiguous_format)
                                  for x in (query, key, value, beta, g)]
    if use_qk_l2norm_in_kernel:
        query, key = _l2norm(query), _l2norm(key)
    query = query * query.shape[-1] ** -0.5
    pad = (chunk_size - t % chunk_size) % chunk_size
    query, key, value = (F.pad(x, (0, 0, 0, pad)) for x in (query, key, value))
    beta, g = (F.pad(x, (0, pad)) for x in (beta, g))
    n_chunks = (t + pad) // chunk_size
    v_beta, k_beta = value * beta.unsqueeze(-1), key * beta.unsqueeze(-1)
    query, key, k_beta, v_beta = [x.reshape(x.shape[0], x.shape[1], -1, chunk_size, x.shape[-1])
                                  for x in (query, key, k_beta, v_beta)]
    g = g.reshape(g.shape[0], g.shape[1], -1, chunk_size)
    upper = torch.ones(chunk_size, chunk_size, dtype=torch.bool, device=query.device).triu(1)
    cum = g.cumsum(dim=3)
    pair = (cum.unsqueeze(4) - cum.unsqueeze(3)).masked_fill(upper, float("-inf")).exp()
    ut = (k_beta @ key.transpose(-1, -2)) * pair
    intra = (query @ key.transpose(-1, -2)) * pair
    dk_beta = k_beta * cum.exp().unsqueeze(-1)
    new_v = torch.linalg.solve_triangular(ut, v_beta, upper=False, unitriangular=True)
    k_cum = torch.linalg.solve_triangular(ut, dk_beta, upper=False, unitriangular=True)
    state = torch.zeros(b, nv, kd, vd, dtype=new_v.dtype, device=new_v.device)
    out = torch.zeros_like(new_v)
    query = query * cum.exp().unsqueeze(-1)
    key = key * (cum[..., -1:] - cum).exp().unsqueeze(-1)
    chunk_decay = cum[..., -1].exp()[..., None, None]
    for i in range(n_chunks):
        v_new = new_v[:, :, i] - k_cum[:, :, i] @ state
        out[:, :, i] = query[:, :, i] @ state + intra[:, :, i] @ v_new
        state = state * chunk_decay[:, :, i] + key[:, :, i].transpose(-1, -2) @ v_new
    out = out.reshape(b, nv, -1, vd)[:, :, :t]
    return out.transpose(1, 2).to(initial_dtype, memory_format=torch.contiguous_format), None


def torch_causal_conv1d(x, weight, bias=None, activation=None):
    """[B, D, T] depthwise causal conv."""
    t = x.shape[-1]
    y = F.conv1d(x.to(weight.dtype), weight.unsqueeze(1), bias, padding=weight.shape[-1] - 1, groups=x.shape[1])[..., :t]
    return (F.silu(y) if activation == "silu" else y).to(x.dtype)


class Kernels:
    def __init__(self, mode: str):
        self.mode = mode
        if mode == "fla":
            from fla.modules.convolution import causal_conv1d
            from fla.ops.gated_delta_rule import chunk_gated_delta_rule

            self.delta = chunk_gated_delta_rule

            def conv(x, weight, bias=None, activation=None):
                y, _ = causal_conv1d(x=x.transpose(1, 2), weight=weight, bias=bias, activation=activation)
                return y.transpose(1, 2)

            self.conv = conv
        else:
            def delta(*a, **k):  # fp32 throughout, like the fla kernel
                with torch.autocast(device_type=a[0].device.type, enabled=False):
                    return torch_chunk_gated_delta_rule(*a, **k)

            self.delta, self.conv = delta, torch_causal_conv1d


# -------------------------------------------------------------------------------------------------------------- layers
def _dequant(q, s, rows: int = 16384):
    """Per-row int8 -> bf16, in row blocks so the fp32 temporary stays small."""
    if q.shape[0] <= rows:
        return (q.float() * s.float()[:, None]).to(torch.bfloat16)
    out = torch.empty(q.shape, dtype=torch.bfloat16, device=q.device)
    for i in range(0, q.shape[0], rows):
        out[i:i + rows] = (q[i:i + rows].float() * s[i:i + rows].float()[:, None]).to(torch.bfloat16)
    return out


class Linear(nn.Module):
    """bf16 weight, or int8 weight + per-row scale dequantized per call (half the memory, same math)."""

    def __init__(self, weight, scale=None):
        super().__init__()
        self.weight, self.scale = weight, scale

    def forward(self, x):
        return F.linear(x, self.weight if self.scale is None else _dequant(self.weight, self.scale))


class RMSNorm(nn.Module):
    def __init__(self, weight, eps):
        super().__init__()
        self.weight, self.eps = weight, eps

    def forward(self, x):
        y = x.float()
        y = y * torch.rsqrt(y.pow(2).mean(-1, keepdim=True) + self.eps)
        return (y * (1.0 + self.weight.float())).type_as(x)


class GatedRMSNorm(nn.Module):
    def __init__(self, weight, eps):
        super().__init__()
        self.weight, self.eps = weight, eps

    def forward(self, x, gate):
        dt = x.dtype
        y = x.float()
        y = y * torch.rsqrt(y.pow(2).mean(-1, keepdim=True) + self.eps)
        return (self.weight * y.to(dt) * F.silu(gate.float())).to(dt)


class _Weights:
    def __init__(self, sd):
        self.sd, self.used = sd, set()

    def raw(self, k):
        self.used.add(k)
        return self.sd[k]

    def __call__(self, prefix) -> Linear:
        s = self.sd.get(prefix + ".weight_scale")
        if s is not None:
            self.used.add(prefix + ".weight_scale")
            s = s.float()
        return Linear(self.raw(prefix + ".weight"), s)


class GatedDeltaNet(nn.Module):
    def __init__(self, c, w, p, kern):
        super().__init__()
        self.nv, self.nk = c["linear_num_value_heads"], c["linear_num_key_heads"]
        self.kd, self.vd = c["linear_key_head_dim"], c["linear_value_head_dim"]
        self.key_dim, self.value_dim = self.kd * self.nk, self.vd * self.nv
        self.in_proj_qkv, self.in_proj_z = w(p + "in_proj_qkv"), w(p + "in_proj_z")
        self.in_proj_b, self.in_proj_a = w(p + "in_proj_b"), w(p + "in_proj_a")
        self.out_proj = w(p + "out_proj")
        self.conv_w = w.raw(p + "conv1d.weight").squeeze(1)
        self.A_log, self.dt_bias = w.raw(p + "A_log"), w.raw(p + "dt_bias")
        self.norm = GatedRMSNorm(w.raw(p + "norm.weight"), c["rms_norm_eps"])
        self.k = kern

    def forward(self, h):
        b, t, _ = h.shape
        qkv = self.k.conv(self.in_proj_qkv(h).transpose(1, 2), self.conv_w, None, activation="silu").transpose(1, 2)
        z = self.in_proj_z(h).reshape(b, t, -1, self.vd)
        beta = self.in_proj_b(h).sigmoid()
        g = -self.A_log.float().exp() * F.softplus(self.in_proj_a(h).float() + self.dt_bias)
        q, k, v = torch.split(qkv, [self.key_dim, self.key_dim, self.value_dim], dim=-1)
        q, k = q.reshape(b, t, -1, self.kd), k.reshape(b, t, -1, self.kd)
        v = v.reshape(b, t, -1, self.vd)
        if self.nv // self.nk > 1:
            q, k = q.repeat_interleave(self.nv // self.nk, dim=2), k.repeat_interleave(self.nv // self.nk, dim=2)
        o, _ = self.k.delta(q, k, v, g=g, beta=beta, initial_state=None, output_final_state=False,
                            use_qk_l2norm_in_kernel=True)
        o = self.norm(o.reshape(-1, self.vd), z.reshape(-1, self.vd)).reshape(b, t, -1)
        return self.out_proj(o)


def _rope(x, cos, sin):
    r = cos.shape[-1]
    xr, xp = x[..., :r], x[..., r:]
    x1, x2 = xr[..., :r // 2], xr[..., r // 2:]
    return torch.cat([xr * cos + torch.cat((-x2, x1), -1) * sin, xp], -1)


class Attention(nn.Module):
    def __init__(self, c, w, p):
        super().__init__()
        self.hd = c["head_dim"]
        self.q_proj, self.k_proj, self.v_proj, self.o_proj = (w(p + n) for n in ("q_proj", "k_proj", "v_proj", "o_proj"))
        self.q_norm = RMSNorm(w.raw(p + "q_norm.weight"), c["rms_norm_eps"])
        self.k_norm = RMSNorm(w.raw(p + "k_norm.weight"), c["rms_norm_eps"])

    def forward(self, h, cos, sin):
        b, t, _ = h.shape
        q, gate = torch.chunk(self.q_proj(h).view(b, t, -1, self.hd * 2), 2, dim=-1)
        q = self.q_norm(q).transpose(1, 2)
        k = self.k_norm(self.k_proj(h).view(b, t, -1, self.hd)).transpose(1, 2)
        v = self.v_proj(h).view(b, t, -1, self.hd).transpose(1, 2)
        q, k = _rope(q, cos, sin), _rope(k, cos, sin)
        o = F.scaled_dot_product_attention(q, k, v, is_causal=t > 1, scale=self.hd ** -0.5, enable_gqa=True)
        return self.o_proj(o.transpose(1, 2).reshape(b, t, -1) * torch.sigmoid(gate.reshape(b, t, -1)))


class MLP(nn.Module):
    def __init__(self, w, p):
        super().__init__()
        self.gate_proj, self.up_proj, self.down_proj = w(p + "gate_proj"), w(p + "up_proj"), w(p + "down_proj")

    def forward(self, x):
        return self.down_proj(F.silu(self.gate_proj(x)) * self.up_proj(x))


class Layer(nn.Module):
    def __init__(self, c, i, w, kern):
        super().__init__()
        p = f"layers.{i}."
        self.kind = c["layer_types"][i]
        self.mixer = GatedDeltaNet(c, w, p + "linear_attn.", kern) if self.kind == "linear_attention" else \
            Attention(c, w, p + "self_attn.")
        self.mlp = MLP(w, p + "mlp.")
        self.ln1 = RMSNorm(w.raw(p + "input_layernorm.weight"), c["rms_norm_eps"])
        self.ln2 = RMSNorm(w.raw(p + "post_attention_layernorm.weight"), c["rms_norm_eps"])

    def forward(self, h, cos, sin):
        x = self.ln1(h)
        h = h + (self.mixer(x) if self.kind == "linear_attention" else self.mixer(x, cos, sin))
        return h + self.mlp(self.ln2(h))


class Backbone(nn.Module):
    """Qwen3.5 text tower, inference only: no cache, no attention mask (batches are right-padded and causal)."""

    def __init__(self, c, w: _Weights, kern: Kernels):
        super().__init__()
        e, es = w.raw("embed_tokens.weight"), w.sd.get("embed_tokens.weight_scale")
        if es is not None:
            w.used.add("embed_tokens.weight_scale")
            e = _dequant(e, es)
        self.embed = e
        self.layers = nn.ModuleList(Layer(c, i, w, kern) for i in range(c["num_hidden_layers"]))
        self.norm = RMSNorm(w.raw("norm.weight"), c["rms_norm_eps"])
        rp = c["rope_parameters"]
        dim = int(c["head_dim"] * rp.get("partial_rotary_factor", 1.0))
        self.inv_freq = (1.0 / (rp["rope_theta"] ** (torch.arange(0, dim, 2, dtype=torch.float) / dim))).to(e.device)

    def forward(self, input_ids):
        h = F.embedding(input_ids, self.embed)
        freqs = torch.arange(input_ids.shape[1], device=h.device, dtype=torch.float)[:, None] * self.inv_freq[None]
        emb = torch.cat([freqs, freqs], -1)
        cos, sin = emb.cos().to(h.dtype)[None, None], emb.sin().to(h.dtype)[None, None]
        for layer in self.layers:
            h = layer(h, cos, sin)
        return self.norm(h)


class DocHead(nn.Module):
    def __init__(self, hidden, n_classes):
        super().__init__()
        self.norm = nn.LayerNorm(hidden)
        self.linear = nn.Linear(hidden, n_classes, bias=False)

    def forward(self, x):
        return self.linear(self.norm(x))


class SegHead(nn.Module):
    """Per-sentence head: [mean, last token state, log #tokens] per sentence -> 2-layer bidirectional transformer over the
    sentences (the document state as a global first token) -> per-sentence logits."""

    def __init__(self, hidden: int, n_classes: int = 3, d: int = 512, layers: int = 2, heads: int = 8, max_units: int = 512):
        super().__init__()
        self.max_units = max_units
        self.proj = nn.Sequential(nn.LayerNorm(2 * hidden + 1), nn.Linear(2 * hidden + 1, d))
        self.glob = nn.Sequential(nn.LayerNorm(hidden), nn.Linear(hidden, d))
        self.pos = nn.Embedding(max_units + 1, d)
        layer = nn.TransformerEncoderLayer(d, heads, 2 * d, 0.1, batch_first=True, norm_first=True)
        self.enc = nn.TransformerEncoder(layer, layers, enable_nested_tensor=False)
        self.out = nn.Sequential(nn.LayerNorm(d), nn.Linear(d, n_classes))

    def forward(self, feats, umask, doc_state):
        b, u, _ = feats.shape
        x = torch.cat([self.glob(doc_state)[:, None], self.proj(feats)], 1)
        x = x + self.pos(torch.arange(u + 1, device=x.device).clamp(max=self.max_units))[None]
        keep = torch.cat([torch.ones(b, 1, dtype=torch.bool, device=x.device), umask], 1)
        return self.out(self.enc(x, src_key_padding_mask=~keep)[:, 1:])


# ------------------------------------------------------------------------------------------------------------ detector
class Detector:
    def __init__(self, model_dir: str | Path, int8: bool = False, device: str | None = None, kernels: str | None = None,
                 tokens_per_batch: int = 16384):
        from safetensors.torch import load_file
        from tokenizers import Tokenizer

        self.dir = Path(model_dir)
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.budget, self.pad_to = tokens_per_batch, 16
        cfg = json.loads((self.dir / "config.json").read_text())
        self.cfg, c, det = cfg, cfg["text"], cfg["detector"]
        self.max_len, self.eos_id, self.pad_id = det["max_len"], cfg["eos_id"], cfg["pad_id"]
        self.policy = json.loads((self.dir / "policy.json").read_text())
        self.tok = Tokenizer.from_file(str(self.dir / "tokenizer.json"))
        self.tok.no_truncation()
        self.tok.no_padding()
        if kernels is None:
            kernels = "torch"
            if self.device.startswith("cuda"):
                try:
                    import fla  # noqa: F401
                    kernels = "fla"
                except ImportError:
                    pass
        self.kernels = kernels
        sd = load_file(str(self.dir / ("int8/model.safetensors" if int8 else "model.safetensors")), device=self.device)
        w = _Weights(sd)
        with torch.device(self.device):
            self.backbone = Backbone(c, w, Kernels(kernels)).eval()
        self.head = DocHead(c["hidden_size"], det["n_classes"]).to(self.device).eval()
        self.head.load_state_dict({k[5:]: v.float() for k, v in sd.items() if k.startswith("head.")})
        s = det["seg"]
        self.seg = SegHead(c["hidden_size"], det["n_classes"], s["d"], s["layers"], s["heads"], s["max_units"])
        self.seg.to(self.device).eval().load_state_dict({k[4:]: v.float() for k, v in sd.items() if k.startswith("seg.")})
        unused = set(sd) - w.used - {k for k in sd if k.startswith(("head.", "seg."))}
        if unused:
            raise RuntimeError(f"unused weights: {sorted(unused)[:5]}")

    @classmethod
    def from_pretrained(cls, name: str, int8: bool = False, **kw) -> "Detector":
        """A local folder, or a Hugging Face repo id (downloads only the bf16 or only the int8 weights)."""
        path = Path(name)
        if not path.exists():
            from huggingface_hub import snapshot_download

            weights = "int8/model.safetensors" if int8 else "model.safetensors"
            path = Path(snapshot_download(name, allow_patterns=["*.json", weights]))
        return cls(path, int8=int8, **kw)

    def _autocast(self):
        return torch.autocast(device_type=self.device.split(":")[0], dtype=torch.bfloat16)

    def _encode(self, strs: list[str]) -> list[list[int]]:
        return [e.ids for e in self.tok.encode_batch(strs, add_special_tokens=False)]

    @torch.inference_mode()
    def predict(self, texts: list[str]) -> np.ndarray:
        """[N, 3] probabilities (human, ai, ai_edited) of each text's first 1,023 tokens (the benchmarked path)."""
        ids = [np.asarray(x[:self.max_len - 1] + [self.eos_id], np.int32) for x in self._encode([normalize_text(t) for t in texts])]
        lengths = np.fromiter((len(x) for x in ids), dtype=np.int64, count=len(ids))
        out = np.zeros((len(ids), 3), dtype=np.float32)
        for mb in _microbatches(np.arange(len(ids)), lengths, self.budget, self.pad_to):
            x, lens = _collate([ids[i] for i in mb], self.pad_id, self.pad_to, self.device)
            with self._autocast():
                hs = self.backbone(x)
                pooled = hs[torch.arange(hs.shape[0], device=hs.device), lens - 1]
                with torch.autocast(device_type=hs.device.type, enabled=False):
                    out[mb] = self.head(pooled.float()).float().cpu().numpy()
        return _softmax(out)

    def verdict(self, p) -> str:
        """The default decision rule: "ai", "ai_edited" or "human". Thresholds (policy.json) were set on held-out human
        texts so that <= 0.7% are called AI-written and <= 1% get any flag."""
        if p[1] >= p[2] and p[1] + 0.5 * p[2] >= self.policy["t_ai"]:
            return "ai"
        if 1 - p[0] >= self.policy["t_edited"]:
            return "ai_edited"
        return "human"

    def _forward_both(self, x, lens, units):
        """One backbone pass -> doc logits [B, 3] and sentence logits [B, U, 3]."""
        b, t = x.shape
        u = max(1, max(len(s) for s, _ in units))
        umap = np.full((b, t), -1, dtype=np.int64)
        uend = np.zeros((b, u), dtype=np.int64)
        umask = np.zeros((b, u), dtype=bool)
        for i, (s, e) in enumerate(units):
            for k in range(len(s)):
                umap[i, s[k]:e[k] + 1] = k
            uend[i, :len(e)] = e
            umask[i, :len(s)] = True
        umap, uend, umask = (torch.from_numpy(a).to(self.device) for a in (umap, uend, umask))
        hs = self.backbone(x)
        h = hs.shape[-1]
        rows = torch.arange(b, device=hs.device)
        pooled = hs[rows, lens - 1]
        with torch.autocast(device_type=hs.device.type, enabled=False):
            doc = self.head(pooled.float())
            valid = umap >= 0
            flat = (umap + rows[:, None] * u)[valid]
            sums = torch.zeros(b * u, h, device=hs.device).index_add_(0, flat, hs[valid].float())
            cnt = torch.zeros(b * u, device=hs.device).index_add_(0, flat, torch.ones_like(flat, dtype=torch.float32))
            mean = (sums / cnt.clamp(min=1)[:, None]).view(b, u, h)
            end = hs[rows[:, None], uend].float()
            seg = self.seg(torch.cat([mean, end, torch.log1p(cnt).view(b, u, 1)], -1), umask, pooled.float())
        return doc, seg

    @torch.inference_mode()
    def analyze(self, text: str, context_tokens: int = 256) -> dict:
        """Verdict, document probabilities and per-sentence labels for one text of any length. Texts over 1,023 tokens are
        scored in windows of whole sentences; each window after the first re-reads up to 256 tokens of the preceding
        sentences as context, and the document probabilities are the windows' average weighted by sentences owned."""
        spans = split_units(text)
        strs = normalize_units(text, spans)
        keep = [k for k, s in enumerate(strs) if s]
        max_body = self.max_len - 1
        windows = []
        encoded = self._encode([" " + strs[k] if j else strs[k] for j,k in enumerate(keep)]) if keep else []
        # Keep every token, including byte-level tokens that share a source character.
        # Multiple windows can own slices of a single sentence; combine its scores by token count.
        enc,owners,coverage=[],[],[]
        for k,ids in zip(keep,encoded):
            for pos in range(0,len(ids),max_body):
                piece=ids[pos:pos+max_body]
                enc.append(piece)
                owners.append(len(enc)-1)
                coverage.append(dict(sentence_index=k,start=spans[k][0],end=spans[k][1],
                                     token_start=pos,token_end=pos+len(piece)))
        keep=owners
        if not enc:
            return dict(status="insufficient_text",verdict=None,probs=dict.fromkeys(LABELS),
                        words=len(text.split()),sentences=[],flagged_fraction=None,
                        coverage=dict(tokens=0,windows=0,subunits=[]))
        start = 0
        while start < len(keep):
            budget = min(context_tokens, max_body // 4, max_body - len(enc[start]))
            ctx = start
            while ctx > 0 and sum(len(e) for e in enc[ctx - 1:start]) <= budget:
                ctx -= 1
            end, n = start, sum(len(e) for e in enc[ctx:start])
            while end < len(keep) and (n + len(enc[end]) <= max_body or end == start):
                n += len(enc[end])
                end += 1
            ids, us, ue, pos = [], [], [], 0
            for j in range(ctx, end):
                e = enc[j]
                us.append(pos), ue.append(pos + max(len(e), 1) - 1)
                ids += e
                pos += len(e)
            owned = np.array([j >= start for j in range(ctx, end)])
            windows.append((np.asarray(ids + [self.eos_id], np.int32), np.asarray(us), np.asarray(ue), owned,
                            np.asarray(keep[ctx:end])))
            start = end
        probs = np.full((len(enc), 3), np.nan, np.float32)
        docs = []
        lengths = np.array([len(w[0]) for w in windows], dtype=np.int64)
        for mb in _microbatches(np.arange(len(windows)), lengths, self.budget, self.pad_to):
            x, lens = _collate([windows[i][0] for i in mb], self.pad_id, self.pad_to, self.device)
            with self._autocast():
                dl, sl = self._forward_both(x, lens, [(windows[i][1], windows[i][2]) for i in mb])
            dp, sp = torch.softmax(dl.float(), -1).cpu().numpy(), torch.softmax(sl.float(), -1).cpu().numpy()
            for r, i in enumerate(mb):
                _, us, _, owned, uidx = windows[i]
                probs[uidx[owned]] = sp[r, :len(us)][owned]
                docs.append((int(owned.sum()), dp[r]))
        sums=np.zeros((len(spans),3))
        counts=np.zeros(len(spans))
        for part,ids,q in zip(coverage,enc,probs):
            k=part["sentence_index"]
            sums[k]+=len(ids)*q
            counts[k]+=len(ids)
        probs=sums/np.maximum(counts[:,None],1)
        w=sum(n for n,_ in docs)
        doc=sum(n*d for n,d in docs)/w
        t_unit = self.policy["t_unit"]
        sentences = []
        for (a,b),q,count in zip(spans,probs,counts):
            if not count:
                continue
            lab = "human" if 1 - q[0] < t_unit else ("ai" if q[1] >= q[2] else "ai_edited")
            sentences.append({"start": a, "end": b, "text": text[a:b], "label": lab, "p": [round(float(v), 4) for v in q]})
        chars = [sum(not ch.isspace() for ch in s["text"]) for s in sentences]
        flagged = sum(c for c, s in zip(chars, sentences) if s["label"] != "human")
        return {"status":"ok","coverage":dict(tokens=sum(map(len,enc)),windows=len(windows),subunits=coverage),"verdict": self.verdict(doc), "probs": {k: round(float(v), 4) for k, v in zip(LABELS, doc)},
                "words": len(re.findall(r"\S+", text)), "flagged_fraction": round(flagged / max(1, sum(chars)), 4),
                "sentences": sentences}


def main():
    ap = argparse.ArgumentParser(description="Is a text human, AI-written or AI-edited?")
    ap.add_argument("text", nargs="*")
    ap.add_argument("--file", action="append", default=[])
    ap.add_argument("--model", default="mesmertech/mesmer-ai-detector-4b", help="HF repo id or local folder")
    ap.add_argument("--int8", action="store_true", help="8-bit weights (about half the memory)")
    ap.add_argument("--device", default=None)
    ap.add_argument("--sentences", action="store_true", help="also print the per-sentence labels")
    a = ap.parse_args()
    texts = list(a.text) + [Path(f).read_text(encoding="utf-8") for f in a.file]
    if not texts:
        ap.error("give a text or --file")
    det = Detector.from_pretrained(a.model, int8=a.int8, device=a.device)
    for t in texts:
        r = det.analyze(t)
        if not a.sentences:
            r.pop("sentences")
        print(json.dumps(r, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
