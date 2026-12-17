"""Chunking, indexing and retrieval.

Chunks are small on purpose (one clause, one table row, one fact) so a buried clause can win over an
early section that shares vocabulary. Each chunk keeps its section heading and the neighbouring
chunks as context, plus page + bbox for the citation.
Ranking = SQLite FTS5 BM25 candidates, re-ranked by IDF-weighted coverage of the query's concepts.
"""
import hashlib
import json
import math
import re
import threading
import time
from collections import OrderedDict

from . import config, db

STOP = set("""a an the of to for in on at by with from and or is are was were be been being what which who whom whose
when where why how does do did our we us you your it its this that these those any all there their them as into
about under over please show tell me give list state stated listed find says say much many has have had per
than then also same same different separately cite""".split())
SYNONYMS = {
    "deadline": ["deadline", "within", "period", "time limit", "days", "hours", "due"],
    "supplied": ["supplied", "supplier", "seller", "sold", "vendor"], "supplier": ["supplier", "supplied", "seller", "sold", "vendor"],
    "manufactured": ["manufactured", "manufacturer", "make", "mill"], "manufacturer": ["manufacturer", "manufactured", "make"],
    "gstin": ["gstin", "gst", "registration number"], "invoice": ["invoice", "bill"], "bill": ["bill", "invoice"],
    "timber": ["timber", "wood", "plywood", "plank", "batten"], "claim": ["claim", "claims"],
    "total": ["total", "amount"], "paid": ["paid", "payment", "neft"],
    "long": ["within", "period", "days", "hours", "weeks", "months", "years"],
}
HEADING = re.compile(r"^(\d+(\.\d+)*\.?\s+[A-Z][A-Z0-9 ,&/()'-]{3,}|SCHEDULE\b.*|ANNEX\w*\b.*|[A-Z][A-Z ,&/()'-]{5,})$")
CLAUSE_START = re.compile(r"^(\d+(\.\d+)+\.?|\(?[a-z]\)|\d+\.)\s+")


# ----------------------------------------------------------------------------- chunking
def build_chunks(pages, data, filename):
    title = filename
    chunks = []
    section = None
    doc_type = data["doc_type"]
    meta_base = f"{doc_type} {filename}"
    for p in pages:
        cur = None
        for b in p["blocks"]:
            if b["type"] == "table":
                cur = None
                header = " | ".join(c["label"] for c in b["columns"])
                for r in b["rows"]:
                    cells = "; ".join(f"{c['label']}: {r['cells'][c['key']]}" for c in b["columns"]
                                      if r["cells"].get(c["key"]) and r["cells"][c["key"]] != "[UNCLEAR]")
                    chunks.append(dict(page_no=p["page_no"], bbox=r["bbox"], kind="table_row", section=section or header,
                                       text=cells.replace("\n", " / "), meta=meta_base))
                if b["totals"]:
                    chunks.append(dict(page_no=p["page_no"], bbox=_union([t["bbox"] for t in b["totals"]]), kind="totals",
                                       section=section or header, text="; ".join(t["text"] for t in b["totals"]),
                                       meta=meta_base))
                continue
            text = b["text"]
            if b.get("flagged") and not b.get("cells"):
                continue  # illegible: never indexed
            text = re.sub(r"\[UNCLEAR - flagged for review\]|\[ILLEGIBLE REGION - flagged for review\]", "", text).strip(" |")
            if not text:
                continue
            if HEADING.match(text) and len(text) < 90 and not b.get("annotation"):
                section = text
                cur = None
                continue
            new_clause = CLAUSE_START.match(text) or cur is None or b.get("annotation") or \
                (cur and (b["bbox"][1] - cur["bbox"][3] > 8 or len(cur["text"]) > 600))
            if new_clause:
                cur = dict(page_no=p["page_no"], bbox=list(b["bbox"]), kind="annotation" if b.get("annotation") else "text",
                           section=section, text=text, meta=meta_base)
                chunks.append(cur)
            else:
                cur["text"] += " " + text
                cur["bbox"] = _union([cur["bbox"], b["bbox"]])
    # facts derived from structured extraction (each anchored to its source line)
    for party in data["parties"]:
        if party["role"] == "register_entry" or not party.get("name_anchor"):
            continue
        role = {"seller": "Seller / supplier", "bill_to": "Bill-to party", "ship_to": "Ship-to party",
                "manufacturer": "Manufacturer", "gst_registrant": "GST registrant (legal name)"}[party["role"]]
        t = f"{role}: {party['name']}" + (f"; GSTIN {party['gstin']}" if party.get("gstin") else "") + \
            (f"; item: {party['item']}" if party.get("item") else "")
        a = party["name_anchor"]
        chunks.append(dict(page_no=a["page"], bbox=a["bbox"], kind="fact", section=role, text=t, meta=meta_base))
    for i, c in enumerate(chunks):
        c["ord"] = i
        same = [x for x in (chunks[i - 1] if i else None, chunks[i + 1] if i + 1 < len(chunks) else None)]
        c["ctx_before"] = same[0]["text"][:400] if same[0] and same[0]["kind"] == c["kind"] else ""
        c["ctx_after"] = same[1]["text"][:400] if same[1] and same[1]["kind"] == c["kind"] else ""
    return chunks


def _union(bbs):
    return [min(b[0] for b in bbs), min(b[1] for b in bbs), max(b[2] for b in bbs), max(b[3] for b in bbs)]


def write_index(c, doc, chunks):
    """Replace this document's chunks (idempotent: a retry never duplicates rows). Caller holds the transaction."""
    c.execute("DELETE FROM chunk_fts WHERE rowid IN (SELECT id FROM chunks WHERE doc_id=?)", (doc["id"],))
    c.execute("DELETE FROM chunks WHERE doc_id=?", (doc["id"],))
    for ch in chunks:
        cur = c.execute(
            "INSERT INTO chunks(doc_id, client_id, firm_id, page_no, bbox, kind, section, text, meta, ctx_before, ctx_after, ord)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (doc["id"], doc["client_id"], doc["firm_id"], ch["page_no"], json.dumps(ch["bbox"]), ch["kind"],
             ch["section"], ch["text"], ch["meta"], ch["ctx_before"], ch["ctx_after"], ch["ord"]))
        c.execute("INSERT INTO chunk_fts(rowid, text, section, meta) VALUES(?,?,?,?)",
                  (cur.lastrowid, ch["text"], ch["section"] or "", ch["meta"]))


# ----------------------------------------------------------------------------- query
IRREGULAR = {"kept": "keep", "held": "hold", "paid": "pay", "sold": "sell", "made": "make", "given": "give",
             "sent": "send", "bought": "buy", "met": "meet", "laid": "lay", "brought": "bring", "taken": "take"}


def stem(w):
    w = w.lower()
    if w in IRREGULAR:
        return IRREGULAR[w]
    for suf in ("ments", "ment", "ings", "ing", "ied", "ies", "ed", "es", "s", "ly"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)] + ("y" if suf in ("ied", "ies") else "")
    return w


def concepts(question):
    words = re.findall(r"[A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*", question)
    out = []
    for w in words:
        lw = w.lower()
        if lw in STOP or len(lw) < 2:
            continue
        variants = SYNONYMS.get(lw, [lw])
        if "-" in lw:
            variants = [lw.replace("-", " ")]
        out.append({"term": lw, "variants": variants})
    seen, uniq = set(), []
    for c in out:
        if c["term"] not in seen:
            seen.add(c["term"])
            uniq.append(c)
    return uniq


def _fts_query(cons):
    parts = []
    for c in cons:
        for v in c["variants"]:
            v = re.sub(r"[^A-Za-z0-9 ]", " ", v).strip()
            if v:
                parts.append('"' + v + '"')
    return " OR ".join(parts)


def _has(text_stems, text_lower, variant):
    if " " in variant:
        return variant in text_lower or all(stem(x) in text_stems for x in variant.split())
    return stem(variant) in text_stems


def search(client_id, question, doc_ids=None, limit=8):
    """Ranked evidence from READY documents of one client workspace only."""
    cons = concepts(question)
    if not cons:
        return [], cons
    q = _fts_query(cons)
    sql = ("SELECT c.*, d.filename, bm25(chunk_fts, 1.0, 0.5, 0.3) AS bm25 FROM chunk_fts "
           "JOIN chunks c ON c.id = chunk_fts.rowid JOIN documents d ON d.id = c.doc_id "
           "WHERE chunk_fts MATCH ? AND c.client_id = ? AND d.client_id = ? AND d.status = 'ready'")
    args = [q, client_id, client_id]
    if doc_ids:
        sql += f" AND c.doc_id IN ({','.join('?' * len(doc_ids))})"
        args += list(doc_ids)
    sql += " ORDER BY bm25 LIMIT 200"
    rows = db.all_(sql, *args)
    if not rows:
        return [], cons
    weights = idf_weights(client_id, cons, doc_ids)
    total_w = sum(weights.values())
    best_bm = min(r["bm25"] for r in rows)
    for r in rows:
        hay = f"{r['text']} {r['section'] or ''} {r['meta'] or ''}".lower()
        st = {stem(x) for x in re.findall(r"[a-z0-9]+", hay)}
        matched = [c["term"] for c in cons if any(_has(st, hay, v) for v in c["variants"])]
        r["matched"] = matched
        r["coverage"] = round(sum(weights[t] for t in matched) / total_w, 3) if total_w else 0
        r["score"] = round(r["coverage"] * 2 + (r["bm25"] / best_bm if best_bm else 0) * 0.5, 4)
        r["bbox"] = json.loads(r["bbox"]) if r["bbox"] else None
    rows.sort(key=lambda r: -r["score"])
    return rows[:limit], cons


def idf_weights(client_id, cons, doc_ids=None):
    """IDF per concept over this workspace's ready chunks: a query word absent from the corpus weighs most,
    so a question about something the documents never mention scores low coverage -> 'Not found'."""
    n = db.one("SELECT COUNT(*) n FROM chunks c JOIN documents d ON d.id=c.doc_id WHERE c.client_id=? AND d.status='ready'",
               client_id)["n"] or 1
    out = {}
    for c in cons:
        q = " OR ".join('"' + re.sub(r"[^A-Za-z0-9 ]", " ", v).strip() + '"' for v in c["variants"] if v.strip())
        df = db.one("SELECT COUNT(*) n FROM chunk_fts JOIN chunks c ON c.id=chunk_fts.rowid JOIN documents d ON d.id=c.doc_id "
                    "WHERE chunk_fts MATCH ? AND c.client_id=? AND d.status='ready'", q, client_id)["n"]
        out[c["term"]] = math.log((n + 1) / (df + 0.5)) + 0.5
    return out


# ----------------------------------------------------------------------------- reuse cache
class AnswerCache:
    """LRU + TTL cache of assembled answers (retrieval + cited context).
    Key = firm, client, document filter, normalised question, the client's index_version, answer mode/model and
    pipeline version. A document becoming Ready bumps index_version in the same transaction, so stale evidence
    can never be served: the old key is simply never asked for again (and ages out)."""

    def __init__(self, max_entries=config.CACHE_MAX_ENTRIES, ttl=config.CACHE_TTL_SECONDS):
        self.max, self.ttl = max_entries, ttl
        self.data = OrderedDict()
        self.lock = threading.Lock()
        self.hits = self.misses = 0

    @staticmethod
    def key(firm_id, client_id, question, doc_ids, index_version, mode):
        norm = " ".join(re.findall(r"[a-z0-9]+", question.lower()))
        raw = json.dumps([firm_id, client_id, sorted(doc_ids or []), norm, index_version, mode, config.PIPELINE_VERSION])
        return hashlib.sha256(raw.encode()).hexdigest()[:24]

    def get(self, k):
        with self.lock:
            v = self.data.get(k)
            if v and time.time() - v[0] < self.ttl:
                self.data.move_to_end(k)
                self.hits += 1
                return v[1]
            if v:
                del self.data[k]
            self.misses += 1
            return None

    def put(self, k, value):
        with self.lock:
            self.data[k] = (time.time(), value)
            self.data.move_to_end(k)
            while len(self.data) > self.max:
                self.data.popitem(last=False)

    def clear(self):
        with self.lock:
            self.data.clear()


CACHE = AnswerCache()
