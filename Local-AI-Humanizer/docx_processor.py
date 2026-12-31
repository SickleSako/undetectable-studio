#!/usr/bin/env python3
"""Word (.docx) formatting presets and paragraph planning for Local-AI-Humanizer."""

from __future__ import annotations

import re
import sys
from collections import Counter
from copy import deepcopy
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches

VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
if str(VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(VENDOR_DIR))

from humanizer import hz_text as T  # noqa: E402

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "Local-AI-Studio" / "mcp_bridge" / "hermes_setup")
)
from document_io import atomic_output, replace_runs


def save_document(doc, path):
    from docx import Document

    return atomic_output(path, lambda tmp: doc.save(str(tmp)), Document)


VALID_FORMAT_PRESETS = ("preserve", "strip_ai", "mla", "apa", "clean")


def resolve_format_preset(format_preset: Optional[str] = None, clean_format: bool = True) -> str:
    """Resolve explicit format_preset or legacy clean_format boolean cleanly.

    Legacy clean_format=True now defaults to 'strip_ai' (removes AI borders, shading,
    highlights, non-black colors, and em-dashes WITHOUT destroying MLA/APA indents,
    double spacing, alignment, or Times New Roman fonts).
    """
    if format_preset is not None and str(format_preset).strip():
        key = str(format_preset).strip().lower()
        if key in ("none", "keep", "off", "false"):
            return "preserve"
        if key in ("strip", "safe", "safe_clean", "ai_strip"):
            return "strip_ai"
        if key in VALID_FORMAT_PRESETS:
            return key
        raise ValueError(
            f"Unsupported format_preset '{format_preset}'. Expected one of: {', '.join(VALID_FORMAT_PRESETS)}"
        )
    return "strip_ai" if clean_format else "preserve"


def normalize_source_prose(text: str, strip: bool = True) -> str:
    """Normalize em-dashes and spaced en-dashes cleanly without altering quoted content."""
    if not text:
        return ""
    masked, rmap = T.mask_protected_spans(text, preserve_quotes=True, preserve_citations=False)
    out = re.sub(r"\s*\u2014\s*", ", ", masked)
    out = re.sub(r"([,:;!?])\s*,\s*", r"\1 ", out)
    out = re.sub(r",\s*,+", ", ", out)
    out = re.sub(r"\s+\u2013\s+", ", ", out)
    out, _ = T.restore_protected_spans(out, rmap)
    return out.strip() if strip else out


def clean_title_punct(text: str, strip: bool = True) -> str:
    return normalize_source_prose(text, strip=strip)


def _remove_child_tags(el, tags: Tuple[str, ...]) -> None:
    for tag in tags:
        for child in list(el.findall(qn(tag))):
            el.remove(child)


def _strip_run_ai_only(r_el) -> None:
    """Strip ONLY AI visual tells (non-black font color, shading, highlight) while keeping font/size/bold/italic."""
    rpr = r_el.find(qn("w:rPr"))
    if rpr is None:
        return
    _remove_child_tags(rpr, ("w:highlight", "w:shd"))
    for col in list(rpr.findall(qn("w:color"))):
        val = (col.get(qn("w:val")) or "").strip().lower()
        if val not in ("", "auto", "000000"):
            rpr.remove(col)


def _strip_run_ai_styling(
    r_el,
    keep_bold: Optional[bool] = None,
    keep_italic: Optional[bool] = None,
    font_name: str = "Calibri",
    size_pt: Optional[float] = None,
) -> None:
    rpr = r_el.find(qn("w:rPr"))
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        r_el.insert(0, rpr)
    has_b = rpr.find(qn("w:b")) is not None
    has_i = rpr.find(qn("w:i")) is not None
    _remove_child_tags(
        rpr,
        (
            "w:color",
            "w:highlight",
            "w:shd",
            "w:rFonts",
            "w:sz",
            "w:szCs",
            "w:b",
            "w:bCs",
            "w:i",
            "w:iCs",
            "w:u",
        ),
    )

    fonts = OxmlElement("w:rFonts")
    fonts.set(qn("w:ascii"), font_name)
    fonts.set(qn("w:hAnsi"), font_name)
    fonts.set(qn("w:cs"), font_name)
    rpr.append(fonts)

    sz_val = str(int((size_pt or 11.0) * 2))
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), sz_val)
    szcs = OxmlElement("w:szCs")
    szcs.set(qn("w:val"), sz_val)
    rpr.append(sz)
    rpr.append(szcs)

    use_b = has_b if keep_bold is None else keep_bold
    use_i = has_i if keep_italic is None else keep_italic
    if use_b:
        rpr.append(OxmlElement("w:b"))
    if use_i:
        rpr.append(OxmlElement("w:i"))


def _has_drawing(p) -> bool:
    p_el = p._p
    return (
        p_el.find(".//" + qn("w:drawing")) is not None
        or p_el.find(".//" + qn("w:pict")) is not None
        or p_el.find(".//{urn:schemas-microsoft-com:vml}shape") is not None
    )


def _has_page_break(p) -> bool:
    for br in p._p.findall(".//" + qn("w:br")):
        if br.get(qn("w:type")) == "page":
            return True
    return False


def _has_p_border(p) -> bool:
    ppr = p._p.pPr
    return ppr is not None and ppr.find(qn("w:pBdr")) is not None


def _all_runs_bold(p) -> bool:
    non_empty = [r for r in p.runs if (r.text or "").strip()]
    return bool(non_empty) and all(bool(r.bold) for r in non_empty)


def _max_run_sz(p) -> float:
    sizes = [r.font.size.pt for r in p.runs if r.font.size is not None]
    return max(sizes) if sizes else 11.0


def _style_str(p) -> str:
    try:
        st = p.style
        return ((st.name or "") + " " + (st.style_id or "")).lower() if st is not None else ""
    except Exception:
        return ""


def _plain_runs(p) -> bool:
    ok_child = {
        qn("w:pPr"),
        qn("w:r"),
        qn("w:hyperlink"),
        qn("w:bookmarkStart"),
        qn("w:bookmarkEnd"),
        qn("w:proofErr"),
        qn("w:permStart"),
        qn("w:permEnd"),
    }
    ok_run = {
        qn("w:rPr"),
        qn("w:t"),
        qn("w:lastRenderedPageBreak"),
        qn("w:noBreakHyphen"),
        qn("w:softHyphen"),
    }
    for child in p._p:
        if child.tag not in ok_child:
            return False
        if child.tag == qn("w:r"):
            for el in child:
                if el.tag not in ok_run:
                    return False
    return True


def _is_heading_para(p, idx: int) -> bool:
    txt = (p.text or "").strip()
    if not txt:
        return False
    st = _style_str(p)
    if any(k in st for k in ("heading", "title", "subtitle")):
        return True
    ppr = p._p.pPr
    if ppr is not None and ppr.find(qn("w:outlineLvl")) is not None:
        return True
    if _has_p_border(p):
        return True
    if _max_run_sz(p) >= 12.5 and len(txt.split()) <= 20:
        return True
    if _all_runs_bold(p) and len(txt.split()) <= 16 and not txt.endswith("."):
        return True
    if idx < 6 and len(txt.split()) <= 14 and not txt.endswith("."):
        return True
    return False


def _is_note_or_caption(txt: str) -> bool:
    low = txt.strip().lower()
    return low.startswith(
        (
            "*data note:",
            "*salary disclosure note:",
            "sources:",
            "source reference:",
            "figure ",
            "table ",
            "note:",
        )
    )


def classify(doc):
    """Walk paragraphs and tables in document order, carrying section state."""
    refs = False
    pmap = {p._p: (i, p) for i, p in enumerate(doc.paragraphs)}
    tables = {t._tbl: t for t in doc.tables}
    for child in doc.element.body:
        if child in pmap:
            i, p = pmap[child]
            text = p.text.strip()
            level = p._p.find("./" + qn("w:pPr") + "/" + qn("w:outlineLvl"))
            top = bool(
                re.search(r"\bheading\s*1\b", _style_str(p))
                or (level is not None and level.get(qn("w:val")) == "0")
                or re.fullmatch(r"appendix(?:\s+[a-z0-9]+)?(?:[:.].*)?", text, re.I)
            )
            if T.REF_TITLE.match(text.strip("*_ :")):
                refs = True
                kind = "heading_or_meta"
            elif top:
                refs = False
                kind = "heading_or_meta"
            elif refs:
                kind = "references"
            elif not text:
                kind = "empty"
            elif _is_heading_para(p, i):
                kind = "heading_or_meta"
            elif _is_note_or_caption(text):
                kind = "source_or_note"
            else:
                kind = "body"
            yield child, kind, p
        elif child in tables:
            yield child, ("references" if refs else "table"), tables[child]


def prose_only(doc):
    chunks = []
    for _, kind, node in classify(doc):
        if kind == "body":
            chunks.append(node.text.strip())
        elif kind == "table":
            seen = set()
            for i, row in enumerate(node.rows):
                if not i and len(node.rows) > 1:
                    continue
                for cell in row.cells:
                    if cell._tc not in seen:
                        chunks.extend(
                            p.text.strip()
                            for p in cell.paragraphs
                            if p.text.strip() and not _is_note_or_caption(p.text)
                        )
                        seen.add(cell._tc)
    return "\n\n".join(chunks)


def plan_docx(
    doc, planner: T.Planner, *, assignment_safe: bool = False
) -> Tuple[List[T.Unit], Dict[int, Tuple[object, List[int], str, bool]], Counter, List[int]]:
    """Plan which .docx paragraphs are prose to rewrite vs headings/metadata/notes/graphics."""
    units: List[T.Unit] = []
    targets: Dict[int, Tuple[object, List[int], str, bool]] = {}
    kept: Counter = Counter()
    heading_indices: List[int] = []
    if assignment_safe:
        from validation import is_assignment_protected_block

    kinds = {node: kind for node, kind, _ in classify(doc)}
    block_index = -1
    for idx, p in enumerate(doc.paragraphs):
        stripped = p.text.strip()
        kind = kinds[p._p]
        if stripped:
            block_index += 1
        if assignment_safe and is_assignment_protected_block(stripped, block_index):
            kept["assignment"] += 1
            continue
        if kind != "body":
            if kind == "heading_or_meta":
                heading_indices.append(idx)
            kept[kind] += 1
            continue
        if _has_drawing(p):
            kept["graphic"] += 1
            continue
        if not _plain_runs(p):
            kept["rich_or_field"] += 1
            continue

        norm = stripped
        is_list = "list" in _style_str(p) or (
            p._p.pPr is not None and p._p.pPr.find(qn("w:numPr")) is not None
        )
        if planner.sizer(norm) < (planner.min_item if is_list else planner.min_prose):
            kept["short"] += 1
            continue

        if planner.sizer(norm) > planner.sizer.max_words:
            pieces, kind = T.cut_long(norm, planner.sizer), "sentences"
        else:
            pieces, kind = [norm], "paragraph"
        ids = []
        for piece in pieces:
            uid = len(units) + 1
            units.append(T.Unit(uid, piece, kind, idx + 1))
            ids.append(uid)
        targets[idx] = (p, ids, T._joiner(norm), is_list)

    # Also plan prose inside Word tables & 1x1 callout boxes while skipping short headers/labels/numbers.
    next_target_key = len(doc.paragraphs)
    seen_tc = set()
    for tbl in doc.tables:
        if kinds[tbl._tbl] == "references":
            continue
        is_callout = len(tbl.rows) == 1 and len(tbl.columns) == 1
        min_cell_words = max(8, planner.min_prose) if is_callout else 12
        for r_idx, row in enumerate(tbl.rows):
            if not is_callout and r_idx == 0 and len(tbl.rows) > 1:
                kept["table_header"] += 1
                continue
            for cell in row.cells:
                tc_id = cell._tc
                if tc_id in seen_tc:
                    continue
                seen_tc.add(tc_id)
                for cp_idx, cp in enumerate(cell.paragraphs):
                    raw = cp.text or ""
                    stripped = raw.strip()
                    if not stripped:
                        continue
                    if assignment_safe and is_assignment_protected_block(stripped, cp_idx):
                        kept["assignment"] += 1
                        continue
                    if _has_drawing(cp):
                        kept["graphic"] += 1
                        continue
                    if _is_note_or_caption(stripped):
                        kept["source_or_note"] += 1
                        continue
                    if not _plain_runs(cp):
                        kept["rich_or_field"] += 1
                        continue
                    if (
                        is_callout
                        and cp_idx == 0
                        and len(stripped.split()) <= 14
                        and not stripped.endswith(".")
                    ):
                        kept["table_heading"] += 1
                        continue
                    norm = stripped
                    if planner.sizer(norm) < min_cell_words:
                        kept["table_short"] += 1
                        continue
                    if planner.sizer(norm) > planner.sizer.max_words:
                        pieces, kind = T.cut_long(norm, planner.sizer), "sentences"
                    else:
                        pieces, kind = [norm], "table_prose"
                    ids = []
                    for piece in pieces:
                        uid = len(units) + 1
                        units.append(T.Unit(uid, piece, kind, next_target_key + 1))
                        ids.append(uid)
                    targets[next_target_key] = (cp, ids, T._joiner(norm), False)
                    next_target_key += 1

    return units, targets, kept, heading_indices


def _set_academic_margins(doc) -> None:
    for sec in doc.sections:
        sec.top_margin = Inches(1.0)
        sec.bottom_margin = Inches(1.0)
        sec.left_margin = Inches(1.0)
        sec.right_margin = Inches(1.0)


def _apply_clean_table_borders(tbl) -> None:
    tblPr = tbl._tbl.tblPr
    if tblPr is not None:
        _remove_child_tags(tblPr, ("w:tblBorders", "w:shd", "w:tblLook"))
        borders = parse_xml(
            f"<w:tblBorders {nsdecls('w')}>"
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
            '<w:left w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
            '<w:right w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
            "</w:tblBorders>"
        )
        tblPr.append(borders)


def _apply_academic_preset(doc, preset: str, preserve_text: bool = False) -> None:
    """Enforce strict MLA or APA 7th Word formatting (TNR 12pt, 1\" margins, 2.0 double spacing, 0.5\" indents)."""
    is_mla = preset == "mla"
    _set_academic_margins(doc)

    # Identify top non-empty lines to distinguish MLA 4-line header block & title
    non_empty_indices = [i for i, p in enumerate(doc.paragraphs) if (p.text or "").strip()]
    header_set = set()
    title_idx: Optional[int] = None
    if is_mla and non_empty_indices:
        # Up to first 4 short non-period paragraphs are MLA header lines (Name, Instructor, Course, Date)
        k = 0
        while k < min(4, len(non_empty_indices)):
            p_i = non_empty_indices[k]
            t = (doc.paragraphs[p_i].text or "").strip()
            if len(t.split()) <= 10 and not t.endswith("."):
                header_set.add(p_i)
                k += 1
            else:
                break
        if k < len(non_empty_indices):
            cand_i = non_empty_indices[k]
            t = (doc.paragraphs[cand_i].text or "").strip()
            if len(t.split()) <= 20 and not t.endswith("."):
                title_idx = cand_i

    in_refs = False
    for idx, p in enumerate(doc.paragraphs):
        txt = (p.text or "").strip()
        is_ref_head = bool(txt and T.REF_TITLE.match(txt.strip("*_ ")))
        if is_ref_head:
            in_refs = True
        is_header_line = idx in header_set
        is_title = (idx == title_idx) or (
            not is_mla
            and idx == (non_empty_indices[0] if non_empty_indices else -1)
            and len(txt.split()) <= 20
            and not txt.endswith(".")
        )
        is_head = _is_heading_para(p, idx) and not is_header_line and not is_title and not is_ref_head

        ppr = p._p.pPr
        if ppr is None:
            ppr = OxmlElement("w:pPr")
            p._p.insert(0, ppr)
        _remove_child_tags(ppr, ("w:pBdr", "w:shd", "w:ind", "w:jc", "w:spacing"))

        sp = OxmlElement("w:spacing")
        sp.set(qn("w:before"), "0")
        sp.set(qn("w:after"), "0")
        sp.set(qn("w:line"), "480")  # exact 2.0 double-spacing
        sp.set(qn("w:lineRule"), "auto")
        ppr.append(sp)

        if is_title or is_ref_head:
            jc = OxmlElement("w:jc")
            jc.set(qn("w:val"), "center")
            ppr.append(jc)
        else:
            jc = OxmlElement("w:jc")
            jc.set(qn("w:val"), "left")
            ppr.append(jc)

        if txt and not is_header_line and not is_title and not is_ref_head and not is_head:
            ind = OxmlElement("w:ind")
            if in_refs:
                # 0.5" hanging indent for Works Cited / References
                ind.set(qn("w:left"), "720")
                ind.set(qn("w:hanging"), "720")
            else:
                # 0.5" first-line indent for body paragraphs
                ind.set(qn("w:firstLine"), "720")
            ppr.append(ind)

        # MLA uses plain 12pt non-bold titles/Works Cited; APA bolds title & headings
        bold_override: Optional[bool]
        if is_mla:
            bold_override = False if (is_title or is_ref_head or is_header_line) else None
        else:
            bold_override = True if (is_title or is_ref_head or is_head) else False

        for r in p._p.findall(qn("w:r")):
            t_el = r.find(qn("w:t"))
            if not preserve_text and t_el is not None and t_el.text and "\u2014" in t_el.text:
                t_el.text = normalize_source_prose(t_el.text, strip=False)
            _strip_run_ai_styling(
                r,
                keep_bold=bold_override,
                keep_italic=None,
                font_name="Times New Roman",
                size_pt=12.0,
            )

    for tbl in doc.tables:
        _apply_clean_table_borders(tbl)
        for r_idx, row in enumerate(tbl.rows):
            for cell in row.cells:
                tcPr = cell._tc.tcPr
                if tcPr is not None:
                    _remove_child_tags(tcPr, ("w:shd", "w:tcBorders"))
                for cp in cell.paragraphs:
                    cppr = cp._p.pPr
                    if cppr is not None:
                        _remove_child_tags(cppr, ("w:shd", "w:pBdr"))
                    for cr in cp._p.findall(qn("w:r")):
                        t_el = cr.find(qn("w:t"))
                        if not preserve_text and t_el is not None and t_el.text and "\u2014" in t_el.text:
                            t_el.text = normalize_source_prose(t_el.text, strip=False)
                        _strip_run_ai_styling(
                            cr,
                            keep_bold=(r_idx == 0 and len(tbl.rows) > 1),
                            keep_italic=None,
                            font_name="Times New Roman",
                            size_pt=11.0,
                        )


def clean_docx_formatting(
    doc, strip_images: bool = False, format_preset: str = "strip_ai", strip_page_breaks: bool = False,
    *, preserve_text: bool = False,
) -> None:
    """Apply the selected Word formatting preset ('preserve' | 'strip_ai' | 'mla' | 'apa' | 'clean')."""
    preset = resolve_format_preset(format_preset, clean_format=True)

    for tag in (["w:drawing", "w:pict"] if strip_images else []) + (["w:br"] if strip_page_breaks else []):
        for node in list(doc.element.body.iter(qn(tag))):
            if tag != "w:br" or node.get(qn("w:type")) == "page":
                node.getparent().remove(node)

    if preset == "preserve":
        return

    if preset == "strip_ai":
        # Safe AI cleanup: remove borders, shading, highlights, non-black text colors, and em-dashes
        # WITHOUT modifying font family, font size, alignment, line spacing, indents, or paragraph styles.
        for p in doc.paragraphs:
            ppr = p._p.pPr
            if ppr is not None:
                _remove_child_tags(ppr, ("w:pBdr", "w:shd"))
            for r in p._p.findall(qn("w:r")):
                t_el = r.find(qn("w:t"))
                if not preserve_text and t_el is not None and t_el.text and "\u2014" in t_el.text:
                    t_el.text = normalize_source_prose(t_el.text, strip=False)
                _strip_run_ai_only(r)
        for tbl in doc.tables:
            tblPr = tbl._tbl.tblPr
            if tblPr is not None:
                _remove_child_tags(tblPr, ("w:shd",))
            for row in tbl.rows:
                for cell in row.cells:
                    tcPr = cell._tc.tcPr
                    if tcPr is not None:
                        _remove_child_tags(tcPr, ("w:shd",))
                    for cp in cell.paragraphs:
                        cppr = cp._p.pPr
                        if cppr is not None:
                            _remove_child_tags(cppr, ("w:pBdr", "w:shd"))
                        for cr in cp._p.findall(qn("w:r")):
                            t_el = cr.find(qn("w:t"))
                            if not preserve_text and t_el is not None and t_el.text and "\u2014" in t_el.text:
                                t_el.text = normalize_source_prose(t_el.text, strip=False)
                            _strip_run_ai_only(cr)
        return

    if preset in ("mla", "apa"):
        _apply_academic_preset(doc, preset, preserve_text)
        return

    # Legacy 'clean' preset: full Calibri 11pt reset for messy raw AI drafts
    for idx, p in enumerate(doc.paragraphs):
        txt = (p.text or "").strip()
        is_meta = idx < 4 and len(txt.split()) <= 12 and not txt.endswith(".")
        is_head = _is_heading_para(p, idx) and not is_meta
        is_title = is_head and (idx == 4 or _max_run_sz(p) >= 15.0)
        is_note = _is_note_or_caption(txt)

        ppr = p._p.pPr
        if ppr is None:
            ppr = OxmlElement("w:pPr")
            p._p.insert(0, ppr)

        _remove_child_tags(ppr, ("w:pBdr", "w:shd", "w:numPr", "w:pStyle", "w:ind", "w:jc", "w:spacing"))

        sp = OxmlElement("w:spacing")
        if is_meta:
            sp.set(qn("w:after"), "20")
            sp.set(qn("w:line"), "276")
            sp.set(qn("w:lineRule"), "auto")
        else:
            sp.set(qn("w:before"), "120" if is_head else "0")
            sp.set(qn("w:after"), "120")
            sp.set(qn("w:line"), "276")
            sp.set(qn("w:lineRule"), "auto")
        ppr.append(sp)

        size_pt = 14.0 if is_title else (12.0 if is_head else 11.0)
        bold_override: Optional[bool] = True if is_head else False
        if is_note:
            bold_override = False

        for r in p._p.findall(qn("w:r")):
            t_el = r.find(qn("w:t"))
            if not preserve_text and t_el is not None and t_el.text:
                if is_head or is_meta or is_note:
                    t_el.text = clean_title_punct(t_el.text, strip=False)
            _strip_run_ai_styling(
                r,
                keep_bold=bold_override,
                keep_italic=False if not is_note else None,
                font_name="Calibri",
                size_pt=size_pt,
            )

    for tbl in doc.tables:
        _apply_clean_table_borders(tbl)
        is_callout = len(tbl.rows) == 1 and len(tbl.columns) == 1
        for r_idx, row in enumerate(tbl.rows):
            for cell in row.cells:
                tcPr = cell._tc.tcPr
                if tcPr is not None:
                    _remove_child_tags(tcPr, ("w:shd", "w:tcBorders"))
                for cp_idx, cp in enumerate(cell.paragraphs):
                    cp_txt = (cp.text or "").strip()
                    is_callout_head = (
                        is_callout and cp_idx == 0 and len(cp_txt.split()) <= 14 and not cp_txt.endswith(".")
                    )
                    cell_bold = is_callout_head if is_callout else (r_idx == 0 and len(tbl.rows) > 1)
                    cppr = cp._p.pPr
                    if cppr is not None:
                        _remove_child_tags(cppr, ("w:shd", "w:pBdr"))
                    for cr in cp._p.findall(qn("w:r")):
                        t_el = cr.find(qn("w:t"))
                        if not preserve_text and t_el is not None and t_el.text:
                            t_el.text = normalize_source_prose(t_el.text, strip=False)
                        _strip_run_ai_styling(
                            cr,
                            keep_bold=cell_bold,
                            keep_italic=False,
                            font_name="Calibri",
                            size_pt=10.5,
                        )


def _inline_runs(p, runs, text):
    """Build replacement XML off-tree. Leave hyperlinks, fields and anchors to the existing mapper."""
    from docx.text.run import Run

    if len(runs) < 2 or any(el.tag not in (qn("w:pPr"), qn("w:r")) for el in p._p):
        return None
    if len(p.runs) != len(runs) or any(
        child.tag not in (qn("w:t"), qn("w:rPr")) for run in runs for child in run._r
    ):
        return None
    def style(run):
        return run._r.rPr.xml if run._r.rPr is not None else ""

    # Choose the predominant plain style, even when a title or font override opens the paragraph.
    plain = [r for r in runs if not (r.bold or r.italic or r.underline or r._r.xpath("./w:rPr/w:rStyle"))]
    if not plain:
        return None
    weights = Counter()
    for run in plain:
        weights[style(run)] += len(run.text)
    base_style = weights.most_common(1)[0][0]
    base = next(r for r in plain if style(r) == base_style)
    spans = []
    for run in runs:
        phrase = run.text.strip()
        if not phrase or style(run) == base_style:
            continue
        for match in re.finditer(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", text):
            a, b = match.span()
            if all(b <= left or a >= right for left, right, _ in spans):
                spans.append((a, b, run))
                break
    if not spans:
        return None
    result = []

    def add(template, value):
        if value:
            clone = Run(deepcopy(template._r), p)
            clone.text = value
            result.append(clone)

    cursor = 0
    for start, end, run in sorted(spans):
        add(base, text[cursor:start])
        add(run, text[start:end])
        cursor = end
    add(base, text[cursor:])
    return result if "".join(r.text for r in result) == text else None


def apply_docx_rewrites(
    targets: Dict[int, Tuple[object, List[int], str, bool]],
    results: Dict[int, str],
    clean_format: bool = True,
    format_preset: Optional[str] = None,
) -> None:
    """Write rewritten text back into paragraphs while honoring the selected formatting preset."""
    preset = resolve_format_preset(format_preset, clean_format=clean_format)
    for p, ids, joiner, _ in targets.values():
        new_text = joiner.join(re.sub(r"\s*\n\s*", joiner, results[u].strip()) for u in ids)
        from docx.text.run import Run

        runs = [Run(r, p) for r in p._p.xpath("./w:r | ./w:hyperlink/w:r") if r.find(qn("w:t")) is not None]
        if new_text == p.text.strip():
            continue
        if _has_drawing(p) or not _plain_runs(p):
            continue
        try:
            rebuilt = _inline_runs(p, runs, new_text)
        except (AttributeError, TypeError, ValueError, IndexError):
            rebuilt = None
        if rebuilt:
            for run in rebuilt:
                runs[0]._r.addprevious(run._r)
            for old in runs:
                p._p.remove(old._r)
            runs = rebuilt
        else:
            replace_runs(runs, new_text)
        for r in runs:
            if preset == "clean":
                _strip_run_ai_styling(
                    r._r, keep_bold=False, keep_italic=False, font_name="Calibri", size_pt=11.0
                )
            elif preset == "strip_ai":
                _strip_run_ai_only(r._r)


def extract_docx_plain_text(doc) -> str:
    """Extract full reading-order text (paragraphs + tables) for whole-document Mesmer scoring."""
    chunks: List[str] = []
    W_P = qn("w:p")
    W_TBL = qn("w:tbl")
    tmap = {tbl._tbl: tbl for tbl in doc.tables}
    pmap = {p._p: p for p in doc.paragraphs}

    for child in doc.element.body:
        if child.tag == W_P and child in pmap:
            t = (pmap[child].text or "").strip()
            if t:
                chunks.append(t)
        elif child.tag == W_TBL and child in tmap:
            for row in tmap[child].rows:
                vals = [" ".join((c.text or "").split()) for c in row.cells]
                chunks.append("\t".join(vals))
    return "\n\n".join(chunks)


def extract_docx_blocks(doc) -> List[Dict[str, object]]:
    """Return reading-order blocks with index and kind ('paragraph' | 'table_row') for diagnostics."""
    blocks: List[Dict[str, object]] = []
    W_P = qn("w:p")
    W_TBL = qn("w:tbl")
    tmap = {tbl._tbl: tbl for tbl in doc.tables}
    pmap = {p._p: p for p in doc.paragraphs}
    idx = 0
    for child in doc.element.body:
        if child.tag == W_P and child in pmap:
            t = (pmap[child].text or "").strip()
            if t:
                blocks.append({"index": idx, "kind": "paragraph", "text": t})
                idx += 1
        elif child.tag == W_TBL and child in tmap:
            for row in tmap[child].rows:
                vals = [" ".join((c.text or "").split()) for c in row.cells]
                t = "\t".join(vals).strip()
                if t:
                    blocks.append({"index": idx, "kind": "table_row", "text": t})
                    idx += 1
    return blocks
