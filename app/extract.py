"""Page extraction: one pipeline for clean text, dense tables and difficult images.

Every page becomes a list of *segments* (a line of text with a bounding box, a confidence and a
source). Selectable-text pages take segments straight from the PDF text layer. OCR is the only
expensive step: it runs on a page with no usable text layer (scans, photos) and on large image
regions of a text page (stamps, handwritten notes). After that, every page goes through the same steps:
  rows -> table detection (header keywords + column alignment) -> column-aware reading order.
Coordinates are always PDF points of the page (images are wrapped into a one-page PDF).
"""
import io
import re
import threading
import time

import fitz
import numpy as np
from PIL import Image

from . import config

fitz.TOOLS.mupdf_display_errors(False)
Image.MAX_IMAGE_PIXELS = config.MAX_IMAGE_PIXELS


class PermanentError(Exception):
    """The input can never succeed (damaged, unsupported, too large): fail without retrying."""


class TransientError(Exception):
    """A step that may succeed if retried (OCR engine hiccup, lock timeout, simulated fault)."""


_ocr = None
_ocr_lock = threading.Lock()
OCR_STATS = {"pages": 0, "seconds": 0.0}


def ocr_engine():
    global _ocr
    with _ocr_lock:
        if _ocr is None:
            from rapidocr_onnxruntime import RapidOCR
            en_rec = config.MODELS_DIR / "en_PP-OCRv3_rec_infer.onnx"
            kw = {}
            if en_rec.exists():  # English recogniser keeps word spacing; default model is zh+en
                kw = {"rec_model_path": str(en_rec), "rec_keys_path": str(config.MODELS_DIR / "en_dict.txt")}
            if config.OCR_THREADS > 0:
                kw.update(intra_op_num_threads=config.OCR_THREADS, inter_op_num_threads=1)
            _ocr = RapidOCR(**kw)
            if config.OCR_DET_MAX_PX > 0:
                # shortcut: patches rapidocr-onnxruntime 1.4.4 internals (pinned); detect on a downscaled copy,
                # recognise from full-size crops. Replace if the library gains a real max-side option.
                from rapidocr_onnxruntime.ch_ppocr_det.utils import DetPreProcess
                det = _ocr.text_det
                det.get_preprocess = lambda _wh: DetPreProcess(config.OCR_DET_MAX_PX, "max", det.mean, det.std)
        return _ocr


def open_document(path, mime):
    try:
        if mime == "application/pdf":
            doc = fitz.open(path, filetype="pdf")
        else:
            with Image.open(path) as im:
                im.verify()  # raises on truncated/corrupt images and decompression bombs
            img = fitz.open(path)
            doc = fitz.open("pdf", img.convert_to_pdf())
    except Exception as e:  # noqa: BLE001 - any parser failure means unreadable input
        raise PermanentError(f"Unreadable or damaged file: {e}") from e
    if doc.page_count == 0:
        raise PermanentError("Unreadable or damaged file: no pages could be read")
    if doc.page_count > config.MAX_PAGES:
        raise PermanentError(f"Too many pages ({doc.page_count}); limit is {config.MAX_PAGES}")
    return doc


# ----------------------------------------------------------------------------- segments
def _seg(text, bbox, conf=1.0, src="text", bold=False, size=0.0):
    return {"text": text, "bbox": [round(v, 1) for v in bbox], "conf": round(conf, 3), "src": src,
            "bold": bold, "size": round(size, 1)}


def text_layer_segments(page):
    segs = []
    for b in page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)["blocks"]:
        if b["type"] != 0:
            continue
        for line in b["lines"]:
            spans = [s for s in line["spans"] if s["text"].strip()]
            if not spans:
                continue
            # split a PDF line where spans are far apart (table cells written as one line)
            cur = [spans[0]]
            for s in spans[1:]:
                if s["bbox"][0] - cur[-1]["bbox"][2] > 12:
                    segs.append(_from_spans(cur))
                    cur = [s]
                else:
                    cur.append(s)
            segs.append(_from_spans(cur))
    return segs


def _from_spans(spans):
    t = re.sub(r"\s+", " ", "".join(s["text"] for s in spans)).strip()
    x0 = min(s["bbox"][0] for s in spans)
    y0 = min(s["bbox"][1] for s in spans)
    x1 = max(s["bbox"][2] for s in spans)
    y1 = max(s["bbox"][3] for s in spans)
    bold = any(s["flags"] & 16 or "bold" in s["font"].lower() for s in spans)
    return _seg(t, (x0, y0, x1, y1), bold=bold, size=max(s["size"] for s in spans))


SUSPICIOUS = re.compile(r"[A-Za-z][+;|~^]|[+;|~^][A-Za-z]|\s[+;~^]\s*$|[^\x20-\x7E₹]")


def ocr_region(page, clip, src):
    """OCR a page region. Returns (segments, flags). Low confidence text is flagged, never trusted."""
    t0 = time.time()
    dpi = int(min(config.OCR_DPI, 1700 * 72 / max(clip.width, 1)))  # cap ~1700px wide: photos are already high-res
    pix = page.get_pixmap(dpi=dpi, clip=clip)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)[:, :, :3]
    try:
        result, _ = ocr_engine()(np.ascontiguousarray(img[:, :, ::-1]))
    except Exception as e:  # noqa: BLE001 - engine failures are worth one more try
        raise TransientError(f"OCR engine error: {e}") from e
    OCR_STATS["pages"] += 1
    OCR_STATS["seconds"] += time.time() - t0
    k = 72.0 / dpi
    segs, flags, boxes_px = [], [], []
    for box, txt, conf in result or []:
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        boxes_px.append((min(xs), min(ys), max(xs), max(ys)))
        bbox = (clip.x0 + min(xs) * k, clip.y0 + min(ys) * k, clip.x0 + max(xs) * k, clip.y0 + max(ys) * k)
        txt = txt.strip()
        if not txt:
            continue
        reason = None
        if conf < config.LOW_CONF:
            reason = "low_ocr_confidence"
        elif SUSPICIOUS.search(txt) and not re.fullmatch(r"[\d,.;\s]+", txt):
            reason = "ambiguous_characters"
        s = _seg(txt, bbox, conf, src)
        if reason:
            s["flag"] = reason
            flags.append({"reason": reason, "bbox": s["bbox"], "confidence": s["conf"],
                          "ocr_candidate": txt, "note": "OCR reading shown for review only; not used as data"})
        segs.append(s)
    for bb in ink_without_text(img, boxes_px):
        bbox = [round(clip.x0 + bb[0] * k, 1), round(clip.y0 + bb[1] * k, 1),
                round(clip.x0 + bb[2] * k, 1), round(clip.y0 + bb[3] * k, 1)]
        flags.append({"reason": "illegible_region", "bbox": bbox, "confidence": None, "ocr_candidate": None,
                      "note": "Marks/ink found but no text could be recognised"})
        segs.append(dict(_seg("[ILLEGIBLE REGION - flagged for review]", bbox, 0.0, src), flag="illegible_region"))
    return segs, flags


def ink_without_text(img, boxes, cell=12):
    """Find blobs of ink that OCR produced no text for (smudges, scribbles). Thin rules are ignored."""
    gray = img.min(axis=2)
    ink = gray < 225  # faint smudges count as ink; isolated scanner grain is filtered by cell density
    for x0, y0, x1, y1 in boxes:
        ink[max(0, int(y0) - 6):int(y1) + 6, max(0, int(x0) - 6):int(x1) + 6] = False
    h, w = ink.shape
    gh, gw = h // cell, w // cell
    if gh == 0 or gw == 0:
        return []
    ratio = ink[:gh * cell, :gw * cell].reshape(gh, cell, gw, cell).mean(axis=(1, 3))
    hot = ratio > 0.12
    seen = np.zeros_like(hot)
    out = []
    for i in range(gh):
        for j in range(gw):
            if not hot[i, j] or seen[i, j]:
                continue
            stack, comp = [(i, j)], []
            seen[i, j] = True
            while stack:
                a, b = stack.pop()
                comp.append((a, b))
                for da, db in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    na, nb = a + da, b + db
                    if 0 <= na < gh and 0 <= nb < gw and hot[na, nb] and not seen[na, nb]:
                        seen[na, nb] = True
                        stack.append((na, nb))
            rows = [c[0] for c in comp]
            cols = [c[1] for c in comp]
            ch, cw = max(rows) - min(rows) + 1, max(cols) - min(cols) + 1
            # a real blob is >=3 cells tall, not a long thin (possibly skewed) table rule, and fairly solid
            if len(comp) >= 9 and min(ch, cw) >= 3 and max(ch, cw) / min(ch, cw) <= 10 and len(comp) / (ch * cw) > 0.45:
                out.append((min(cols) * cell, min(rows) * cell, (max(cols) + 1) * cell, (max(rows) + 1) * cell))
    return out


def page_segments(page):
    """Returns (segments, flags, method)."""
    segs = text_layer_segments(page)
    area = page.rect.width * page.rect.height
    if sum(len(s["text"]) for s in segs) < 25:
        osegs, flags = ocr_region(page, page.rect, "ocr")
        return segs + osegs, flags, "ocr"
    flags = []
    method = "text"
    for info in page.get_image_info():
        r = fitz.Rect(info["bbox"]) & page.rect
        if r.is_empty or r.width * r.height < 0.02 * area:
            continue
        osegs, oflags = ocr_region(page, r, "ocr-image-region")
        for s in osegs:
            s["annotation"] = True
        segs += osegs
        flags += oflags
        method = "mixed"
    return segs, flags, method


# ----------------------------------------------------------------------------- layout
HEADER_WORDS = {
    "description": r"description|particulars|item|goods|product|details|vendor name|name",
    "qty": r"qty|quantity",
    "unit_price": r"rate|unit price|price|unit cost",
    "amount": r"amount|value|line total|total",
    "hsn": r"hsn|sac|hsn\s*/\s*sac|hsn\s*code",
    "unit": r"unit|uom|per",
    "sno": r"s\.?\s?no|sr\.?\s?no|sl\.?(\s?no)?|#",
    "gstin": r"gstin|gst no",
    "state": r"state",
    "category": r"category",
}
TOTAL_WORDS = re.compile(r"\b(sub\s*total|taxable(\s+value)?|total|cgst|sgst|igst|utgst|cess|gst|tax|round(ing)?\s*off|amount due|"
                         r"balance due|net amount|discount|freight)\b", re.I)


def header_key(text):
    t = text.strip().lower().rstrip(":")
    for key, pat in HEADER_WORDS.items():
        if re.fullmatch(rf"({pat})(\s*\(.*\))?", t):
            return key
    return None


def group_rows(segs):
    rows = []
    for s in sorted(segs, key=lambda s: ((s["bbox"][1] + s["bbox"][3]) / 2, s["bbox"][0])):
        y0, y1 = s["bbox"][1], s["bbox"][3]
        placed = False
        for row in rows[-3:]:
            ry0, ry1 = row["y0"], row["y1"]
            overlap = min(y1, ry1) - max(y0, ry0)
            if overlap > 0.5 * min(y1 - y0, ry1 - ry0):
                row["segs"].append(s)
                row["y0"], row["y1"] = min(ry0, y0), max(ry1, y1)
                placed = True
                break
        if not placed:
            rows.append({"segs": [s], "y0": y0, "y1": y1})
    for r in rows:
        r["segs"].sort(key=lambda s: s["bbox"][0])
    rows.sort(key=lambda r: r["y0"])
    return rows


def row_text(segs):
    out = ""
    for i, s in enumerate(segs):
        if i:
            gap = s["bbox"][0] - segs[i - 1]["bbox"][2]
            out += " | " if gap > 15 else " "
        out += s["text"]
    return out


def union(bbs):
    return [round(min(b[0] for b in bbs), 1), round(min(b[1] for b in bbs), 1),
            round(max(b[2] for b in bbs), 1), round(max(b[3] for b in bbs), 1)]


def find_tables(rows, carry=None):
    """Detect tables from a header row of known column names. Returns list of (start, end, table).
    `carry` is an unfinished table from the previous page (no totals seen) to continue."""
    tables = []
    i = 0
    open_cols = carry["columns"] if carry else None
    while i < len(rows):
        keys = [header_key(s["text"]) for s in rows[i]["segs"]]
        known = {k for k in keys if k}
        is_header = len(rows[i]["segs"]) >= 3 and (len(known) >= 3 or (len(known) >= 2 and sum(map(bool, keys)) >= len(keys) - 1))
        if is_header:
            cols = []
            for s, k in zip(rows[i]["segs"], keys):
                cols.append({"key": k or f"col{len(cols)}", "label": s["text"], "x0": s["bbox"][0], "x1": s["bbox"][2]})
            start, end, table = _collect(rows, i + 1, cols, rows[i])
            tables.append((i, end, table))
            i = end
            open_cols = None
            continue
        if open_cols and i < 3 and _aligned(rows[i], open_cols) >= 2:  # continuation at top of page
            start, end, table = _collect(rows, i, open_cols, None)
            table["continued"] = True
            tables.append((i, end, table))
            i = end
            open_cols = None
            continue
        i += 1
    return tables


def _col_for(seg, cols):
    cx0, cx1 = seg["bbox"][0], seg["bbox"][2]
    best, best_ov = None, -1e9
    for idx, c in enumerate(cols):
        left = c["x0"] - 6
        right = cols[idx + 1]["x0"] - 2 if idx + 1 < len(cols) else 1e9
        ov = min(cx1, right) - max(cx0, left)
        # right-aligned numbers may start left of their header: also score by right-edge proximity
        ov = max(ov, -abs(cx1 - c["x1"]))
        if ov > best_ov:
            best, best_ov = c["key"], ov
    return best


def _aligned(row, cols):
    return len({_col_for(s, cols) for s in row["segs"]}) if len(row["segs"]) >= 2 else 0


def _collect(rows, i, cols, header_row):
    table = {"columns": [{"key": c["key"], "label": c["label"]} for c in cols], "rows": [], "totals": [],
             "header_bbox": union([s["bbox"] for s in header_row["segs"]]) if header_row else None,
             "complete": False, "_cols": cols}
    last_y = header_row["y1"] if header_row else rows[i]["y0"]
    j = i
    desc_key = next((c["key"] for c in cols if c["key"] == "description"), None)
    while j < len(rows):
        row = rows[j]
        txt = row_text(row["segs"])
        gap = row["y0"] - last_y
        if gap > 45:
            break
        label = row["segs"][0]["text"]
        if TOTAL_WORDS.search(label) and len(row["segs"]) <= 3 and not re.match(r"^\d+$", label):
            table["totals"].append({"label": label, "value_text": row["segs"][-1]["text"] if len(row["segs"]) > 1 else None,
                                    "bbox": union([s["bbox"] for s in row["segs"]]), "text": txt})
            table["complete"] = True
            last_y = row["y1"]
            j += 1
            continue
        if table["totals"]:
            break
        cells = {}
        for s in row["segs"]:
            k = _col_for(s, cols)
            t = "[UNCLEAR]" if s.get("flag") else s["text"]  # flagged OCR never becomes a value
            cells[k] = (cells[k] + " " + t) if k in cells else t
        cell_boxes = {_col_for(s, cols): s["bbox"] for s in row["segs"]}
        if len(row["segs"]) == 1 and desc_key and list(cells) == [desc_key] and table["rows"]:
            prev = table["rows"][-1]  # wrapped description line
            prev["cells"][desc_key] = prev["cells"].get(desc_key, "") + "\n" + cells[desc_key]
            prev["bbox"] = union([prev["bbox"], row["segs"][0]["bbox"]])
        elif len(row["segs"]) >= 2 and _aligned(row, cols) >= 2:
            table["rows"].append({"cells": cells, "cell_boxes": cell_boxes,
                                  "bbox": union([s["bbox"] for s in row["segs"]]),
                                  "conf": min(s["conf"] for s in row["segs"]),
                                  "flagged": any(s.get("flag") for s in row["segs"])})
        else:
            break
        last_y = row["y1"]
        j += 1
    return i, j, table


LABEL_LIKE = re.compile(r"(\d+[.)]\s*)?[A-Za-z][A-Za-z ,/&()'.-]{1,45}:?")


def reading_order(rows, width):
    """Order non-table rows; detect a two-column layout by a vertical gutter near the page middle."""
    if sum(len(r["segs"]) for r in rows) < 6:
        return rows
    # gutter = x with the longest run of consecutive rows that have content on both sides of x;
    # a row with a segment crossing x ends the run (titles, full-width paragraphs)
    best_run, gx = 0, None
    edges = [e for r in rows for s in r["segs"] for e in (s["bbox"][0], s["bbox"][2])]
    for x in np.arange(width * 0.3, width * 0.7, 3.0):
        if any(abs(e - x) < 9 for e in edges):  # a gutter needs clear whitespace on both sides
            continue
        run = longest = 0
        for r in rows:
            if any(s["bbox"][0] < x < s["bbox"][2] for s in r["segs"]):
                run = 0
            elif any(s["bbox"][2] <= x for s in r["segs"]) and any(s["bbox"][0] >= x for s in r["segs"]):
                run += 1
                longest = max(longest, run)
        if longest > best_run:
            best_run, gx = longest, x
    if best_run < 3:
        return rows
    # a label/value form (e.g. "Legal Name    Arcadia Steel") must stay row-wise, not be read as two columns
    lefts = [t for t in (" ".join(s["text"] for s in r["segs"] if s["bbox"][2] <= gx) for r in rows) if t]
    if sum(1 for t in lefts if LABEL_LIKE.fullmatch(t)) >= 0.7 * len(lefts):
        return rows
    out, band = [], []

    def flush():
        lefts = [s for s in band if s["bbox"][2] <= gx]
        rights = [s for s in band if s["bbox"][0] >= gx]
        out.extend(group_rows(lefts) + group_rows(rights))
        band.clear()

    for r in rows:
        if any(s["bbox"][0] < gx < s["bbox"][2] for s in r["segs"]):
            flush()
            out.append(r)
        else:
            band.extend(r["segs"])
    flush()
    for r in out:
        r["column_split"] = True
    return out


def layout_page(segs, width, carry=None):
    """Returns (blocks, open_table). Blocks are lines and tables in reading order."""
    rows = group_rows(segs)
    tables = find_tables(rows, carry)
    blocks, cursor = [], 0
    for start, end, table in tables:
        blocks += _line_blocks(reading_order(rows[cursor:start], width))
        blocks.append(dict(type="table", **{k: v for k, v in table.items() if k != "_cols"}))
        cursor = end
    blocks += _line_blocks(reading_order(rows[cursor:], width))
    open_table = None
    if tables and not tables[-1][2]["complete"] and tables[-1][1] >= len(rows) - 2:
        open_table = {"columns": tables[-1][2]["_cols"]}
    return blocks, open_table


def _line_blocks(rows):
    out = []
    for r in rows:
        segs = r["segs"]
        flagged = [s for s in segs if s.get("flag")]
        text = row_text([s if not s.get("flag") else dict(s, text=f"[UNCLEAR - flagged for review]")
                         if s.get("flag") != "illegible_region" else s for s in segs])
        out.append({"type": "line", "text": text, "bbox": union([s["bbox"] for s in segs]),
                    "conf": min(s["conf"] for s in segs), "src": segs[0]["src"],
                    "bold": all(s["bold"] for s in segs), "size": max(s["size"] for s in segs),
                    "annotation": any(s.get("annotation") for s in segs), "flagged": bool(flagged),
                    "cells": [{"text": s["text"], "bbox": s["bbox"]} for s in segs if not s.get("flag")]})
    return out


def table_text(t):
    lines = [" | ".join(c["label"] for c in t["columns"])] if t["header_bbox"] else []
    for r in t["rows"]:
        lines.append(" | ".join(r["cells"].get(c["key"], "").replace("\n", " / ") for c in t["columns"]))
    lines += [x["text"] for x in t["totals"]]
    return "\n".join(lines)


def transcribe(blocks):
    out = []
    for b in blocks:
        if b["type"] == "table":
            out.append(table_text(b))
        elif b.get("annotation"):
            out.append(f"[annotation, OCR of image region, conf {b['conf']:.2f}] {b['text']}")
        else:
            out.append(b["text"])
    return "\n".join(out)


def extract_document(path, mime, on_page=None):
    """Returns list of page dicts: page_no (1-based), width, height, method, blocks, text, flags."""
    doc = open_document(path, mime)
    pages, carry = [], None
    for i, page in enumerate(doc):
        segs, flags, method = page_segments(page)
        blocks, carry = layout_page(segs, page.rect.width, carry)
        pages.append({"page_no": i + 1, "width": page.rect.width, "height": page.rect.height, "method": method,
                      "blocks": blocks, "text": transcribe(blocks),
                      "flags": [dict(f, page=i + 1) for f in flags]})
        if on_page:
            on_page(i + 1)
    if not any(p["text"].strip() for p in pages):
        raise PermanentError("No readable text found on any page")
    return pages


def render_page(path, mime, page_no, highlight=None, dpi=110, crop=False):
    doc = open_document(path, mime)
    if not 1 <= page_no <= doc.page_count:
        raise ValueError("page out of range")
    page = doc[page_no - 1]
    clip = None
    if highlight and crop:
        r = fitz.Rect(highlight)
        clip = fitz.Rect(r.x0 - 40, r.y0 - 30, r.x1 + 40, r.y1 + 30) & page.rect
    pix = page.get_pixmap(dpi=dpi, clip=clip)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    if highlight:
        from PIL import ImageDraw
        k = dpi / 72.0
        ox, oy = (clip.x0, clip.y0) if clip else (0, 0)
        x0, y0, x1, y1 = [(v - o) * k for v, o in zip(highlight, (ox, oy, ox, oy))]
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)
        d.rectangle((x0 - 3, y0 - 3, x1 + 3, y1 + 3), fill=(255, 214, 0, 70), outline=(230, 120, 0, 255), width=3)
        img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
