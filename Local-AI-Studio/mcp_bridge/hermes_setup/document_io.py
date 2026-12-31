"""Portable office helpers. Ship alongside the Hermes PPTX client."""

import os
import tempfile
import zipfile
from difflib import SequenceMatcher
from pathlib import Path


def replace_runs(runs, text):
    """Map existing run boundaries through matching text and interpolate changed spans."""
    old = "".join(r.text or "" for r in runs)
    if old == text:
        return
    if not old:
        if runs:
            runs[0].text = text
        return
    edits = SequenceMatcher(None, old, text, autojunk=False).get_opcodes()
    ends = [0]
    pos = 0
    for run in runs[:-1]:
        pos += len(run.text or "")
        for _, a, b, x, y in edits:
            if a <= pos <= b and b > a:
                ends.append(x + round((pos - a) * (y - x) / (b - a)))
                break
    ends.append(len(text))
    for run, start, end in zip(runs, ends, ends[1:]):
        if run.text != text[start:end]:
            run.text = text[start:end]


def atomic_output(path, writer, reader=None):
    path = Path(path).expanduser().absolute()
    parent = path.parent.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=parent, suffix=path.suffix, delete=False) as f:
        temp = Path(f.name)
    try:
        writer(temp)
        if reader:
            with zipfile.ZipFile(temp) as package:
                if package.testzip() is not None:
                    raise ValueError("Corrupt office archive")
            reader(str(temp))
        with temp.open("rb+") as f:
            os.fsync(f.fileno())
        index = 1
        while True:
            dest = parent / (path.name if index == 1 else f"{path.stem} ({index}){path.suffix}")
            try:
                dest.touch(exist_ok=False)
                break
            except FileExistsError:
                index += 1
        try:
            os.replace(temp, dest)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        return dest
    finally:
        temp.unlink(missing_ok=True)


def save_text(path, text):
    return atomic_output(path, lambda tmp: tmp.write_text(text, encoding="utf-8"))
