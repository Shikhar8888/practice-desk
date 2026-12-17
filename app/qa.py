"""Evidence-backed answers.

A question is split into sub-questions ("who supplied X", "who manufactured it", "what GSTIN ...").
Role questions are answered from the structured facts extracted from READY documents (line items,
parties with anchors), so seller, bill-to party, manufacturer and GST registrant stay distinct and
nothing is inferred from one role to another. Everything else is answered from ranked clause-level
passages. Below a coverage threshold the answer is "Not found in the indexed documents".
"""
import json
import re

from . import config, db, llm, search
from .fields import norm_name

NOT_FOUND = "Not found in the indexed documents."
MIN_COVERAGE = 0.55
DURATION = re.compile(r"\b(\d+)\s*(business days?|working days?|hours?|days?|weeks?|months?)\b", re.I)


class Ctx:
    def __init__(self, client_id, doc_ids):
        self.client_id, self.doc_ids = client_id, doc_ids
        self.docs = load_docs(client_id, doc_ids)
        self.cites = []
        self.subject_items = []
        self.suppliers = {}
        self.manufacturers = []

    def cite(self, doc, anc, kind, role=None, section=None, before="", after=""):
        key = (doc["id"], anc["page"], tuple(anc["bbox"] or []))
        for c in self.cites:
            if c["key"] == key:
                return c["n"]
        n = len(self.cites) + 1
        self.cites.append({"n": n, "key": key, "doc_id": doc["id"], "filename": doc["filename"], "page": anc["page"],
                           "bbox": anc["bbox"], "text": anc["text"], "kind": kind, "role": role, "section": section,
                           "context_before": before, "context_after": after})
        return n


def load_docs(client_id, doc_ids):
    sql = ("SELECT d.id, d.filename, e.doc_type, e.data_json FROM documents d JOIN extractions e ON e.doc_id=d.id "
           "WHERE d.client_id=? AND d.status='ready'")
    args = [client_id]
    if doc_ids:
        sql += f" AND d.id IN ({','.join('?' * len(doc_ids))})"
        args += list(doc_ids)
    out = []
    for r in db.all_(sql, *args):
        r["data"] = json.loads(r.pop("data_json"))
        out.append(r)
    return out


def split_question(q):
    parts = []
    for sent in re.split(r"(?<=[?.!])\s+", q.strip()):
        sent = sent.strip().rstrip("?.! ")
        if not sent or re.match(r"^(cite|show|list them|please cite|include|give citations)\b", sent, re.I):
            continue
        for p in re.split(r"(?:,\s*(?:and\s+)?|\s+and\s+)(?=(?:who|what|which|when|where|how|does|do|did|is|are)\b)",
                          sent, flags=re.I):
            if p.strip():
                parts.append(p.strip())
    return parts or [q]


def intent(sq):
    s = sq.lower()
    if re.search(r"\bgstin\b|\bgst (registration )?(number|no)\b|\bgst registration\b", s):
        return "gstin"
    if re.search(r"manufactur|\bmade\b|\bmaker\b|\bmill\b", s):
        return "manufacturer"
    if re.search(r"\bsuppl(ied|ier|iers)\b|\bsold\b|\bseller\b|\bvendor\b|\bbought\b|\bpurchased\b", s):
        return "supplier"
    if re.search(r"\bbill(ed)?[\s-]to\b|\bbuyer\b|\bbilled\b", s):
        return "bill_to"
    return "search"


# ----------------------------------------------------------------------------- matching helpers
GENERIC_ITEM_WORDS = {"stock", "goods", "item", "items", "material", "materials", "product", "products", "supplies"}


def item_terms(item):
    toks = [t for t in re.findall(r"[a-z0-9]+", item.lower()) if t not in search.STOP]
    # "steel stock" asks about steel: a generic word must not have to appear on the invoice line
    toks = [t for t in toks if t not in GENERIC_ITEM_WORDS] or toks
    return [search.SYNONYMS.get(t, [t]) for t in toks]


def desc_matches(desc, terms):
    head = re.split(r"[,(\n]", desc or "", maxsplit=1)[0].lower()  # main noun phrase; "steel toe" in a shoe's details is not steel
    st = {search.stem(w) for w in re.findall(r"[a-z0-9]+", head)}
    return bool(terms) and all(any(search.stem(v) in st for v in variants) for variants in terms)


def split_items(text):
    text = re.sub(r"\b(our|the|a|an|us|to us|for us|of|stock of|all)\b", " ", text, flags=re.I)
    return [i.strip(" .,") for i in re.split(r",|\band\b|&|/", text) if i.strip(" .,")]


def invoice_docs(ctx):
    return [d for d in ctx.docs if d["data"].get("invoice")]


def party(doc, role):
    return next((p for p in doc["data"]["parties"] if p["role"] == role), None)


# ----------------------------------------------------------------------------- handlers
def do_supplier(ctx, sq):
    m = re.search(r"(?:suppl(?:ied|ier of|iers of|ier for)|sold|seller of|vendor (?:of|for)|bought|purchased)\s+(.*)$", sq, re.I)
    items = split_items(m.group(1)) if m and m.group(1).strip() else []
    items = [i for i in items if not re.fullmatch(r"(it|them|this|these|us)", i, re.I)] or ctx.subject_items
    ctx.subject_items = items
    lines, found_any = [], False
    if not items:
        sellers = {}
        for d in invoice_docs(ctx):
            s = party(d, "seller")
            if s:
                sellers.setdefault(s["name"], []).append((d, s))
        if not sellers:
            return {"status": "not_found", "text": NOT_FOUND}
        for name, refs in sellers.items():
            ns = [ctx.cite(d, s["name_anchor"], "fact", "seller") for d, s in refs]
            lines.append(f"**{name}** is the seller on {len(refs)} document(s) {cite_str(ns)}")
        return {"status": "answered", "text": "\n".join(lines)}
    for item in items:
        terms = item_terms(item)
        hits = []
        for d in invoice_docs(ctx):
            for li in d["data"]["invoice"]["line_items"]:
                if desc_matches(li["description"], terms):
                    hits.append((d, li))
        sales = [(d, li) for d, li in hits if d["doc_type"] == "invoice"]
        returns = [(d, li) for d, li in hits if d["doc_type"] != "invoice"]
        if not sales:
            lines.append(f"- **{item}**: {NOT_FOUND[:-1]} (no invoice line item matches).")
            continue
        found_any = True
        by_seller = {}
        for d, li in sales:
            s = party(d, "seller")
            by_seller.setdefault(s["name"] if s else None, []).append((d, li, s))
        for seller, refs in by_seller.items():
            d0, li0, s0 = refs[0]
            ns = []
            if s0:
                ns.append(ctx.cite(d0, s0["name_anchor"], "fact", "seller", "Seller / supplier"))
            for d, li, _ in refs[:2]:
                ns.append(ctx.cite(d, li["anchor"], "table_row", "line item"))
            inv_no = d0["data"]["invoice"]["invoice_number"]["value"]
            g = f", GSTIN {s0['gstin']} as printed on the bill" if s0 and s0.get("gstin") else ""
            if seller:
                ctx.suppliers.setdefault(item, []).append({"name": seller, "doc": d0, "party": s0})
                lines.append(f"- **{item}**: supplied by **{seller}**, the seller on invoice {inv_no}{g} "
                             f"(line item: “{li0['description'].splitlines()[0]}”) {cite_str(ns)}")
            else:
                lines.append(f"- **{item}**: appears on invoice {inv_no} but the seller could not be identified "
                             f"on that document {cite_str(ns)}")
        for d, li in returns[:1]:
            n = ctx.cite(d, li["anchor"], "table_row", "credit note line")
            no = d["data"]["invoice"]["invoice_number"]["value"]
            lines.append(f"  - also on {d['doc_type'].replace('_', ' ')} {no} (a return/adjustment, not a supply) {cite_str([n])}")
    return {"status": "answered" if found_any else "not_found", "text": "\n".join(lines)}


def do_manufacturer(ctx, sq):
    m = re.search(r"(?:manufactured|made|manufacturer of|maker of)\s+(.*)$", sq, re.I)
    items = split_items(m.group(1)) if m and m.group(1).strip() else []
    items = [i for i in items if not re.fullmatch(r"(it|them|this|these|the same)", i, re.I)] or ctx.subject_items
    ctx.subject_items = items
    terms_list = [item_terms(i) for i in items]
    found = {}
    for d in ctx.docs:
        lines_match = [li for li in (d["data"].get("invoice") or {}).get("line_items", [])
                       if any(desc_matches(li["description"], t) for t in terms_list)] if items else []
        for p in d["data"]["parties"]:
            if p["role"] != "manufacturer":
                continue
            if items and p.get("item") and not any(desc_matches(p["item"], t) for t in terms_list):
                continue
            if items and not p.get("item") and not lines_match:
                continue  # a manufacturer statement on a document that has none of the asked-about items
            found.setdefault(norm_name(p["name"]), {"name": p["name"], "refs": []})["refs"].append((d, p))
    subject = ", ".join(items) if items else "the items"
    if not found:
        sup = sorted({s["name"] for v in ctx.suppliers.values() for s in v})
        extra = (f" {', '.join(sup)} {'is' if len(sup) == 1 else 'are'} only shown as the seller on the bill; "
                 "a seller is not assumed to be the manufacturer.") if sup else ""
        return {"status": "not_found", "text": f"{NOT_FOUND[:-1]}: no indexed document states who manufactured {subject}.{extra}"}
    lines = []
    for v in found.values():
        ns = [ctx.cite(d, p["name_anchor"], "fact", "manufacturer", "Manufacturer") for d, p in v["refs"][:3]]
        ctx.manufacturers.append(v["name"])
        lines.append(f"**{v['name']}** is stated as the manufacturer of {subject} {cite_str(ns)}")
    sellers = {norm_name(s["name"]): s["name"] for vs in ctx.suppliers.values() for s in vs}
    for k, v in sellers.items():
        if k not in found:
            lines.append(f"Note: the seller **{v}** and the manufacturer are different parties: the bill names "
                         f"{v} as seller and the manufacturer separately.")
    return {"status": "answered", "text": "\n".join(lines)}


def do_gstin(ctx, sq):
    s = sq.lower()
    targets, label = [], ""
    if "manufactur" in s:
        if not ctx.manufacturers:
            do_manufacturer(ctx, sq if re.search(r"manufacturer of\s+\w", s) else "who manufactured it")
        targets, label = list(dict.fromkeys(ctx.manufacturers)), "manufacturer"
    elif re.search(r"suppl|seller|vendor", s):
        m = re.search(r"([\w-]+(?:\s+[\w-]+)?)\s+(?:supplier|seller|vendor)\b", s)
        words = [w for w in (m.group(1).split() if m else []) if w not in search.STOP and w not in ("gstin", "listed")]
        items = [" ".join(words)] if words else []
        if items and not any(i in ctx.suppliers for i in items):
            do_supplier(ctx, "who supplied " + " and ".join(items))
        names = [x["name"] for i in (items or list(ctx.suppliers)) for x in ctx.suppliers.get(i, [])]
        targets, label = list(dict.fromkeys(names)), f"{' / '.join(items)} supplier" if items else "supplier"
    elif re.search(r"bill(ed)?[\s-]to|buyer|our gstin|client", s):
        targets = list({p["name"] for d in ctx.docs for p in d["data"]["parties"] if p["role"] == "bill_to"})
        label = "bill-to party"
    else:  # explicit name in the question
        qtok = set(norm_name(sq).split())
        names = {p["name"] for d in ctx.docs for p in d["data"]["parties"] if p.get("name")}
        targets = [n for n in names if len(set(norm_name(n).split()) & qtok) >= 2]
    if not targets:
        return {"status": "not_found", "text": f"{NOT_FOUND[:-1]}: the documents do not establish who the {label or 'party'} is, "
                                               "so no GSTIN can be given."}
    lines, status = [], "not_found"
    prefer_listed = bool(re.search(r"\blisted\b|\bon the (bill|invoice)\b|\bprinted\b", s))
    for name in targets:
        key = norm_name(name)
        srcs = []
        for d in ctx.docs:
            for p in d["data"]["parties"]:
                if p.get("gstin") and norm_name(p["name"]) == key:
                    srcs.append((d, p))
        order = {"seller": 0, "gst_registrant": 1, "register_entry": 2, "bill_to": 3} if prefer_listed else \
            {"gst_registrant": 0, "seller": 1, "register_entry": 2, "bill_to": 3}
        srcs.sort(key=lambda dp: order.get(dp[1]["role"], 9))
        near = []
        for d in ctx.docs:
            for p in d["data"]["parties"]:
                if p.get("gstin") and p.get("name") and norm_name(p["name"]) != key:
                    a, b = set(key.split()), set(norm_name(p["name"]).split())
                    if len(a & b) >= 2 and len(a & b) / len(a | b) >= 0.4:
                        near.append((d, p))
        if not srcs:
            lines.append(f"{NOT_FOUND[:-1]}: no GSTIN for **{name}** ({label}) appears in the indexed documents.")
        else:
            status = "answered"
            gstins = {}
            for d, p in srcs:
                gstins.setdefault(p["gstin"], []).append((d, p))
            for g, refs in gstins.items():
                desc = []
                for d, p in refs[:3]:
                    n = ctx.cite(d, p["gstin_anchor"] or p["name_anchor"], "fact", p["role"])
                    where = {"gst_registrant": "its GST registration certificate", "seller": "the supplier's bill",
                             "register_entry": "the vendor register", "bill_to": "the bill-to block"}[p["role"]]
                    desc.append(f"{where} ({d['filename']}, p.{p['name_anchor']['page']}) [{n}]")
                lines.append(f"GSTIN for **{name}** ({label}): **{g}**, from " + "; ".join(desc))
            if len(gstins) > 1:
                lines.append(f"Conflict: {len(gstins)} different GSTINs are shown for {name}. Each citation is listed "
                             "above; verify against the GST portal before filing.")
        for d, p in near[:2]:
            n = ctx.cite(d, p["gstin_anchor"] or p["name_anchor"], "fact", p["role"])
            lines.append(f"Not used: **{p['name']}** (GSTIN {p['gstin']}) in {d['filename']} has a similar but "
                         f"different legal name [{n}].")
    return {"status": status, "text": "\n".join(lines)}


def do_bill_to(ctx, sq):
    refs = [(d, p) for d in ctx.docs for p in d["data"]["parties"] if p["role"] == "bill_to"]
    if not refs:
        return {"status": "not_found", "text": NOT_FOUND}
    names = {}
    for d, p in refs:
        names.setdefault(p["name"], []).append(ctx.cite(d, p["name_anchor"], "fact", "bill_to"))
    return {"status": "answered", "text": "\n".join(f"Bill-to party: **{n}** {cite_str(ns[:3])}" for n, ns in names.items())}


def do_search(ctx, sq):
    results, cons = search.search(ctx.client_id, sq, ctx.doc_ids)
    good = [r for r in results if r["coverage"] >= MIN_COVERAGE]
    if not good:
        return {"status": "not_found", "text": NOT_FOUND, "evidence": []}
    top = good[0]
    doc = {"id": top["doc_id"], "filename": top["filename"]}
    n = ctx.cite(doc, {"page": top["page_no"], "bbox": top["bbox"], "text": top["text"]}, top["kind"], None,
                 top["section"], top["ctx_before"], top["ctx_after"])
    sentence = best_sentence(top["text"], cons)
    where = f"{top['filename']}, p.{top['page_no']}" + (f", section “{top['section']}”" if top["section"] else "")
    lines = [f"“{sentence}” ({where}) [{n}]"]
    evidence = [top]
    seen_docs = {top["doc_id"]}
    for r in good[1:]:
        if len(evidence) >= 3:
            break
        if r["doc_id"] not in seen_docs or DURATION.search(r["text"]):
            evidence.append(r)
            seen_docs.add(r["doc_id"])
    return {"status": "answered", "text": "\n".join(lines), "evidence": evidence}


def best_sentence(text, cons):
    sents = re.split(r"(?<=[.;])\s+(?=[A-Z0-9])", text)
    if len(sents) == 1:
        return text
    def score(s):
        sl = s.lower()
        st = {search.stem(w) for w in re.findall(r"[a-z0-9]+", sl)}
        return sum(1 for c in cons if any(search._has(st, sl, v) for v in c["variants"]))
    return max(sents, key=score)


def conflicts(ctx, parts):
    """Different durations stated by different passages on the same topic: show all, explain the precedence
    language the documents themselves use. Never silently pick one."""
    ev = []
    for p in parts:
        for r in p.get("evidence", []):
            if r["id"] not in {e["id"] for e in ev}:
                ev.append(r)
    stated = []
    for r in ev:
        m = DURATION.search(r["text"])
        if m:
            stated.append((r, m.group(0)))
    if len({d.lower() for _, d in stated}) < 2:
        return None
    # different numbers in one document are usually different rules (12 months retention vs 2 days access);
    # report a conflict only across documents, or when a passage itself uses precedence language
    if len({r["doc_id"] for r, _ in stated}) < 2 and not any(
            re.search(r"notwithstanding|supersede|amend", r["text"], re.I) for r, _ in stated):
        return None
    lines = ["**Different deadlines are stated; both are shown:**"]
    for r, dur in stated:
        doc = {"id": r["doc_id"], "filename": r["filename"]}
        n = ctx.cite(doc, {"page": r["page_no"], "bbox": r["bbox"], "text": r["text"]}, r["kind"], None, r["section"],
                     r["ctx_before"], r["ctx_after"])
        lines.append(f"- **{dur}**: {r['filename']} p.{r['page_no']}" + (f" ({r['section']})" if r["section"] else "") +
                     f": “{r['text'][:220]}{'…' if len(r['text']) > 220 else ''}” [{n}]")
    why = []
    for r, dur in stated:
        t = r["text"].lower()
        if "notwithstanding" in t:
            why.append(f"the {dur} provision ({r['filename']} p.{r['page_no']}) says it applies *notwithstanding* the general clause, so it is the specific rule")
        if re.search(r"does not amend|not amend|operational guidance", t):
            why.append(f"{r['filename']} states it does not amend the agreement, and that a specific period in an agreement applies")
    extra = search.search(ctx.client_id, "does not amend agreement specific period applies", ctx.doc_ids)[0]
    for r in extra[:3]:
        if re.search(r"does not amend", r["text"], re.I) and r["id"] not in {x["id"] for x, _ in stated}:
            doc = {"id": r["doc_id"], "filename": r["filename"]}
            n = ctx.cite(doc, {"page": r["page_no"], "bbox": r["bbox"], "text": r["text"]}, r["kind"], None, r["section"],
                         r["ctx_before"], r["ctx_after"])
            why.append(f"{r['filename']} p.{r['page_no']}: “{r['text'][:200]}” [{n}]")
            break
    if why:
        lines.append("Why the distinction matters: " + "; ".join(dict.fromkeys(why)) + ".")
    else:
        lines.append("The documents do not say which one prevails. Review both before relying on either.")
    return "\n".join(lines)


def cite_str(ns):
    return "".join(f"[{n}]" for n in dict.fromkeys(ns))


HANDLERS = {"supplier": do_supplier, "manufacturer": do_manufacturer, "gstin": do_gstin, "bill_to": do_bill_to,
            "search": do_search}


def answer(client_id, question, doc_ids=None):
    ctx = Ctx(client_id, doc_ids)
    parts = []
    for sq in split_question(question):
        kind = intent(sq)
        res = HANDLERS[kind](ctx, sq)
        res.update(question=sq, intent=kind)
        parts.append(res)
    conflict = conflicts(ctx, parts)
    status = "answered" if all(p["status"] == "answered" for p in parts) else \
        "not_found" if all(p["status"] == "not_found" for p in parts) else "partial"
    if len(parts) == 1:
        text = parts[0]["text"]
    else:
        text = "\n\n".join(f"**Q{i + 1}. {p['question']}?**\n{p['text']}" for i, p in enumerate(parts))
    if conflict:
        text += "\n\n" + conflict
    mode = "extractive"
    if config.LLM_API_KEY and status != "not_found":
        llm_text = llm.compose(question, text, ctx.cites)
        if llm_text:
            text, mode = llm_text, f"llm:{config.LLM_MODEL}"
    cites = [{k: v for k, v in c.items() if k != "key"} for c in ctx.cites]
    return {"answer": text, "status": status, "mode": mode, "conflict": bool(conflict),
            "parts": [{k: v for k, v in p.items() if k != "evidence"} for p in parts], "citations": cites}
