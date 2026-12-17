"""Structured data from laid-out pages: document type, key/values, parties, invoice fields.

Rules are label-based (not tied to one layout). Every value carries an anchor:
{page, bbox, text} so it can be verified against the source. Missing values are None (never 0).
"""
import re
from datetime import datetime

GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z]\b")
ROLE_LABELS = [
    ("seller", re.compile(r"^(sold by|seller|supplier|supplied by|from|vendor|billed by|issued by)\b\s*:?\s*(.*)$", re.I)),
    ("bill_to", re.compile(r"^(bill(ed)? to|buyer|customer|invoice to|recipient)\b\s*:?\s*(.*)$", re.I)),
    ("ship_to", re.compile(r"^(ship(ped)? to|consignee|deliver(y)? to)\b\s*:?\s*(.*)$", re.I)),
]
MANUFACTURER_RE = re.compile(r"\b(?:manufacturer(?: of [^:]{1,40})?|manufactured by|make|mfr)\s*:\s*([A-Z][^,;()\n]+)", re.I)
COMPANY_TAIL = re.compile(r"\b(limited|ltd|llp|pvt|private|co|company|corporation|corp|inc|industries|enterprises|traders)\b\.?", re.I)


def anchor(page, bbox, text):
    return {"page": page, "bbox": bbox, "text": text}


def norm_name(s):
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    for a, b in (("limited", "ltd"), ("private", "pvt"), ("company", "co"), ("and", "&")):
        s = re.sub(rf"\b{a}\b", b, s)
    return " ".join(s.split())


def parse_number(text):
    """'1,10,250.00' -> 110250.0 ; '(1,200)' -> -1200 ; '[UNCLEAR]' / '' -> None."""
    if text is None:
        return None
    t = text.strip()
    if not t or "UNCLEAR" in t:
        return None
    t = t.replace(";", ",").replace("Rs.", "").replace("Rs", "").replace("INR", "").replace("₹", "").strip()
    neg = t.startswith("(") and t.endswith(")")
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", t)
    if not m:
        return None
    v = float(m.group(0).replace(",", ""))
    return -v if neg else v


def parse_date(text):
    t = text.strip()
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%b %d, %Y"):
        try:
            return datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def lines_of(pages):
    """All non-table line blocks in reading order with page numbers."""
    for p in pages:
        for b in p["blocks"]:
            if b["type"] == "line":
                yield p["page_no"], b


def tables_of(pages):
    for p in pages:
        for b in p["blocks"]:
            if b["type"] == "table":
                yield p["page_no"], b


def classify(pages):
    first = pages[0]["text"].lower()[:1500]
    tables = [t for _, t in tables_of(pages)]
    if re.search(r"credit note", first):
        return "credit_note"
    if re.search(r"debit note", first):
        return "debit_note"
    if re.search(r"registration certificate|reg-06", first):
        return "gst_registration"
    if re.search(r"\b(tax invoice|invoice|bill of supply)\b", first) and any(
            any(c["key"] == "amount" for c in t["columns"]) for t in tables):
        return "invoice"
    if sum(len(t["rows"]) for t in tables) >= 20 and any(any(c["key"] == "gstin" for c in t["columns"]) for t in tables):
        return "register"
    if "agreement" in first[:400]:
        return "agreement"
    if "notice" in first[:400]:
        return "notice"
    return "document"


def key_values(pages):
    out = []
    for page_no, b in lines_of(pages):
        cells = b.get("cells") or []
        texts = [c["text"] for c in cells]
        # "Label: value" segments (several per row allowed)
        for c in cells:
            m = re.match(r"^\s*(?:\d+\.\s*)?([A-Za-z][A-Za-z .,/&()'-]{1,45}?)\s*:\s*(.+)$", c["text"])
            if m:
                out.append({"key": m.group(1).strip(), "value": m.group(2).strip(), "anchor": anchor(page_no, c["bbox"], c["text"])})
        # "1. | Label | Value" rows (registration certificates, forms)
        if 2 <= len(texts) <= 3 and not any(":" in t for t in texts):
            lab, val = (re.sub(r"^\d+[.)]\s*", "", texts[-2]), texts[-1])
            if re.match(r"^[A-Za-z][A-Za-z ,/&()'-]{2,50}$", lab):
                out.append({"key": lab.strip(), "value": val.strip(),
                            "anchor": anchor(page_no, cells[-1]["bbox"], " ".join(texts))})
    return out


def kv_get(kvs, pattern):
    for kv in kvs:
        if re.fullmatch(pattern, kv["key"], re.I):
            return kv
    return None


def parties(pages, kvs, doc_type):
    found = []
    lines = list(lines_of(pages))
    current = None
    for idx, (page_no, b) in enumerate(lines):
        text = b["text"]
        role_hit = None
        for role, rx in ROLE_LABELS:
            m = rx.match(text)
            if m and len(text) < 80:
                role_hit = role
                rest = re.sub(r"^\(.*?\)", "", m.groups()[-1]).strip(" :|")  # "Buyer (Bill to)" -> no inline name
                name_text, name_bbox, name_idx = rest, b["bbox"], idx
                if not rest and idx + 1 < len(lines):
                    p2, b2 = lines[idx + 1]
                    name_text, name_bbox, name_idx = b2["text"].split(" | ")[0], b2["bbox"], idx + 1
                current = {"role": role, "name": name_text or None,
                           "name_anchor": anchor(page_no, name_bbox, name_text), "gstin": None, "gstin_anchor": None,
                           "method": "label"}
                found.append(current)
                break
        if role_hit:
            continue
        for g in GSTIN_RE.findall(text.replace(" ", "")) if "GSTIN" in text.upper() or GSTIN_RE.search(text) else []:
            if current and current["gstin"] is None and not b.get("flagged"):
                current["gstin"] = g
                current["gstin_anchor"] = anchor(page_no, b["bbox"], text)
            elif current is None and doc_type in ("invoice", "credit_note", "debit_note"):
                # GSTIN in the header before any role label: the issuer (heuristic, marked as such)
                top = next((bb for _, bb in lines[:idx] if bb["bold"] and not re.search(r"invoice|note|bill", bb["text"], re.I)), None)
                current = {"role": "seller", "name": top["text"] if top else None,
                           "name_anchor": anchor(page_no, top["bbox"], top["text"]) if top else None,
                           "gstin": g, "gstin_anchor": anchor(page_no, b["bbox"], text), "method": "heuristic:header-issuer"}
                found.append(current)
        if b["type"] == "line" and re.match(r"^(invoice|credit note|debit note|date)\b", text, re.I):
            current = None  # header blocks end where document metadata starts
    # manufacturer statements anywhere (line items "Make: X", notes "Manufacturer of items 1-2: X")
    for page_no, b in lines:
        for m in MANUFACTURER_RE.finditer(b["text"]):
            found.append(_manufacturer(m.group(1), page_no, b["bbox"], b["text"]))
    for page_no, t in tables_of(pages):
        for r in t["rows"]:
            desc = r["cells"].get("description", "")
            for m in MANUFACTURER_RE.finditer(desc):
                found.append(_manufacturer(m.group(1), page_no, r["cell_boxes"].get("description", r["bbox"]), desc,
                                           item=desc.split("\n")[0]))
    if doc_type == "gst_registration":
        legal = kv_get(kvs, r"legal name( of business)?")
        reg = kv_get(kvs, r"(registration number|gstin|gstin/uin)")
        trade = kv_get(kvs, r"trade name.*")
        if legal:
            found.append({"role": "gst_registrant", "name": legal["value"], "name_anchor": legal["anchor"],
                          "gstin": reg["value"] if reg and GSTIN_RE.fullmatch(reg["value"]) else None,
                          "gstin_anchor": reg["anchor"] if reg else None, "method": "label",
                          "trade_name": trade["value"] if trade else None})
    if doc_type == "register":
        for page_no, t in tables_of(pages):
            keys = [c["key"] for c in t["columns"]]
            if "gstin" in keys and "description" in keys:
                for r in t["rows"]:
                    g = r["cells"].get("gstin", "")
                    if GSTIN_RE.fullmatch(g):
                        found.append({"role": "register_entry", "name": r["cells"].get("description"),
                                      "name_anchor": anchor(page_no, r["bbox"], " | ".join(r["cells"].values())),
                                      "gstin": g, "gstin_anchor": anchor(page_no, r["cell_boxes"].get("gstin", r["bbox"]), g),
                                      "method": "table-row"})
    seen, out = set(), []
    for p in found:
        if not p["name"]:
            continue
        p["name"] = re.sub(r"\s+", " ", p["name"]).strip(" .,|")
        key = (p["role"], norm_name(p["name"]), p.get("item"), p["name_anchor"]["page"] if p["name_anchor"] else 0)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _manufacturer(name, page_no, bbox, text, item=None):
    name = name.strip()
    m = COMPANY_TAIL.search(name)
    if m:  # cut after the company suffix: "Arcadia Steel Works Limited, Vapi" -> "...Limited"
        name = name[:m.end()]
    return {"role": "manufacturer", "name": name, "name_anchor": anchor(page_no, bbox, text), "gstin": None,
            "gstin_anchor": None, "method": "statement", "item": item}


def invoice_fields(pages, kvs, plist, doc_type):
    warnings = []
    seller = next((p for p in plist if p["role"] == "seller"), None)
    bill_to = next((p for p in plist if p["role"] == "bill_to"), None)
    inv = kv_get(kvs, r"(tax )?(invoice|bill|credit note|debit note)\s*(no\.?|number|#)")
    date_kv = kv_get(kvs, r"(invoice |credit note |document |bill )?dated?")
    cur_kv = kv_get(kvs, r"currency")
    currency = None
    cur_anchor = None
    if cur_kv:
        currency = cur_kv["value"].upper()[:3]
        cur_anchor = cur_kv["anchor"]
    else:
        alltext = " ".join(p["text"] for p in pages)
        if re.search(r"₹|\bINR\b|\bRs\.?\s?\d", alltext):
            currency = "INR"
            warnings.append({"type": "currency_inferred", "detail": "Currency not labelled; inferred INR from symbols"})
        else:
            warnings.append({"type": "currency_missing", "detail": "No currency stated in the document"})

    items, totals = [], []
    for page_no, t in tables_of(pages):
        keys = {c["key"] for c in t["columns"]}
        if "amount" not in keys or "description" not in keys:
            continue
        for r in t["rows"]:
            c = r["cells"]
            item = {
                "description": c.get("description"),
                "hsn": c.get("hsn") or None,
                "quantity": parse_number(c.get("qty")),
                "unit": c.get("unit") or None,
                "unit_price": parse_number(c.get("unit_price")),
                "amount": parse_number(c.get("amount")),
                "anchor": anchor(page_no, r["bbox"], " | ".join(v.replace("\n", " / ") for v in c.values())),
                "flagged": r.get("flagged", False),
            }
            if r.get("flagged"):
                warnings.append({"type": "row_has_flagged_cells", "page": page_no, "bbox": r["bbox"],
                                 "detail": f"Row '{(item['description'] or '')[:40]}' has an unclear cell; value left empty for review"})
            if None not in (item["quantity"], item["unit_price"], item["amount"]) and \
                    abs(item["quantity"] * item["unit_price"] - item["amount"]) > max(1.0, 0.005 * item["amount"]):
                warnings.append({"type": "row_arithmetic_mismatch", "page": page_no, "bbox": r["bbox"],
                                 "detail": f"{item['quantity']} x {item['unit_price']} != {item['amount']}"})
            items.append(item)
        for x in t["totals"]:
            totals.append({"label": x["label"], "value": parse_number(x["value_text"]),
                           "anchor": anchor(page_no, x["bbox"], x["text"])})

    def find_total(pattern):
        return next((x for x in reversed(totals) if re.search(pattern, x["label"], re.I)), None)

    grand = find_total(r"grand total|invoice total|total amount|amount payable|net amount|total credit|amount due|^total$")
    sub = find_total(r"sub\s*total|taxable")
    taxes = [x for x in totals if re.search(r"gst|tax|cess", x["label"], re.I) and x is not grand and x is not sub]
    rows_sum = round(sum(i["amount"] for i in items if i["amount"] is not None), 2) if items else None
    if any(i["amount"] is None for i in items):
        warnings.append({"type": "rows_missing_amount", "detail": "Some rows have no readable amount; sums are partial"})
    if sub and sub["value"] is not None and rows_sum is not None and abs(sub["value"] - rows_sum) > 1.0:
        warnings.append({"type": "total_mismatch", "page": sub["anchor"]["page"], "bbox": sub["anchor"]["bbox"],
                         "detail": f"Displayed '{sub['label']}' {sub['value']:,.2f} but extracted rows sum to {rows_sum:,.2f} "
                                   f"(difference {sub['value'] - rows_sum:,.2f}). Not corrected."})
    if grand and grand["value"] is not None:
        base = sub["value"] if sub and sub["value"] is not None else rows_sum
        if base is not None:
            expected = round(base + sum(x["value"] or 0 for x in taxes), 2)
            if abs(expected - grand["value"]) > 1.0:
                warnings.append({"type": "total_mismatch", "page": grand["anchor"]["page"], "bbox": grand["anchor"]["bbox"],
                                 "detail": f"Displayed total {grand['value']:,.2f} != {'subtotal' if sub else 'rows'} + taxes "
                                           f"{expected:,.2f}. Not corrected."})
    elif items:
        warnings.append({"type": "total_missing", "detail": "No total line found"})

    def field(value, anc):
        return {"value": value, "anchor": anc}

    return {
        "vendor": field(seller["name"] if seller else None, seller["name_anchor"] if seller else None),
        "vendor_gstin": field(seller["gstin"] if seller else None, seller["gstin_anchor"] if seller else None),
        "bill_to": field(bill_to["name"] if bill_to else None, bill_to["name_anchor"] if bill_to else None),
        "invoice_number": field(inv["value"] if inv else None, inv["anchor"] if inv else None),
        "date": {"value": parse_date(date_kv["value"]) if date_kv else None, "raw": date_kv["value"] if date_kv else None,
                 "anchor": date_kv["anchor"] if date_kv else None},
        "currency": field(currency, cur_anchor),
        "line_items": items,
        "rows_sum": rows_sum,
        "subtotal": field(sub["value"], sub["anchor"]) if sub else field(None, None),
        "taxes": [{"label": x["label"], "value": x["value"], "anchor": x["anchor"]} for x in taxes],
        "total": field(grand["value"], grand["anchor"]) if grand else field(None, None),
    }, warnings


def build(pages):
    doc_type = classify(pages)
    kvs = key_values(pages)
    plist = parties(pages, kvs, doc_type)
    data = {"doc_type": doc_type, "parties": plist, "key_values": kvs, "warnings": [], "invoice": None}
    if doc_type in ("invoice", "credit_note", "debit_note"):
        data["invoice"], data["warnings"] = invoice_fields(pages, kvs, plist, doc_type)
    data["flags"] = [f for p in pages for f in p["flags"]]
    if data["flags"]:
        data["warnings"].append({"type": "regions_flagged_for_review", "detail": f"{len(data['flags'])} region(s) need human review"})
    return data
