"""Background processing: a durable job queue in the documents table.

States: queued -> processing(stage=extraction) -> processing(stage=indexing) -> ready
                                   \\-> failed(error_stage=extraction|indexing)
- Claim is an atomic UPDATE with a lease; a crash leaves the lease to expire and the job is re-queued.
- Extraction output is committed before indexing starts, so an indexing retry does not redo OCR.
- Indexing replaces the document's chunks and flips status to ready in ONE transaction, and bumps the
  client's index_version (cache invalidation). Readers never see a half-indexed document.
- Transient errors retry with exponential backoff up to max_attempts; permanent errors fail at once.
- Per-firm concurrency cap: one firm's big batch cannot take every worker.
"""
import json
import logging
import threading
import time
import traceback

from . import config, db, extract, fields, search

log = logging.getLogger("worker")


def event(c, doc_id, ev, detail=""):
    c.execute("INSERT INTO job_events(doc_id,at,event,detail) VALUES(?,?,?,?)", (doc_id, time.time(), ev, detail[:500]))


def recover_expired_leases(cutoff=None):
    """Jobs whose worker died (restart/crash) go back to the queue; attempts already counted, so a crash loop ends."""
    now = time.time()
    cutoff = now if cutoff is None else cutoff
    with db.tx() as c:
        rows = c.execute("SELECT id, attempts, max_attempts, stage FROM documents WHERE status='processing' AND lease_until<?",
                         (cutoff,)).fetchall()
        for r in rows:
            if r["attempts"] >= r["max_attempts"]:
                c.execute("UPDATE documents SET status='failed', error_stage=?, last_error=?, updated_at=? WHERE id=?",
                          (r["stage"], "Worker lost during processing; attempts exhausted", now, r["id"]))
                event(c, r["id"], "failed", "lease expired, attempts exhausted")
            else:
                c.execute("UPDATE documents SET status='queued', next_run_at=?, updated_at=? WHERE id=?", (now, now, r["id"]))
                event(c, r["id"], "requeued", "lease expired (worker restart or crash)")
    return len(rows)


def claim():
    now = time.time()
    with db.tx() as c:
        row = c.execute(
            "SELECT d.* FROM documents d WHERE d.status='queued' AND d.next_run_at<=? "
            "AND (SELECT COUNT(*) FROM documents x WHERE x.firm_id=d.firm_id AND x.status='processing') < ? "
            "ORDER BY (SELECT COUNT(*) FROM documents x WHERE x.firm_id=d.firm_id AND x.status='processing'), "
            "d.next_run_at, d.created_at LIMIT 1", (now, config.PER_FIRM_CONCURRENCY)).fetchone()
        if not row:
            return None
        c.execute("UPDATE documents SET status='processing', attempts=attempts+1, lease_until=?, updated_at=?, progress=NULL "
                  "WHERE id=? AND status='queued'", (now + config.LEASE_SECONDS, now, row["id"]))
        event(c, row["id"], "processing", f"attempt {row['attempts'] + 1}, stage {row['stage']}")
    d = dict(row)
    d["attempts"] += 1
    return d


def _maybe_fault(doc, stage):
    f = doc.get("fault") or ""
    if f == f"transient_{stage}" and doc["attempts"] == 1:
        raise extract.TransientError(f"Simulated transient {stage} error (first attempt only)")
    if f == f"permanent_{stage}":
        raise extract.TransientError(f"Simulated {stage} outage (fails every attempt)")


def run_extraction(doc):
    _maybe_fault(doc, "extraction")

    def progress(n):
        with db.tx() as c:
            c.execute("UPDATE documents SET progress=?, lease_until=? WHERE id=?",
                      (f"page {n}", time.time() + config.LEASE_SECONDS, doc["id"]))

    pages = extract.extract_document(doc["storage_path"], doc["mime"], on_page=progress)
    data = fields.build(pages)
    with db.tx() as c:  # replace, so a retry after a partial write cannot duplicate pages
        c.execute("DELETE FROM pages WHERE doc_id=?", (doc["id"],))
        for p in pages:
            c.execute("INSERT INTO pages(doc_id,page_no,width,height,method,text,blocks_json,flags_json) VALUES(?,?,?,?,?,?,?,?)",
                      (doc["id"], p["page_no"], p["width"], p["height"], p["method"], p["text"], json.dumps(p["blocks"]),
                       json.dumps(p["flags"])))
        c.execute("INSERT OR REPLACE INTO extractions(doc_id,doc_type,data_json) VALUES(?,?,?)",
                  (doc["id"], data["doc_type"], json.dumps(data)))
        c.execute("UPDATE documents SET stage='indexing', page_count=?, updated_at=? WHERE id=?",
                  (len(pages), time.time(), doc["id"]))
        event(c, doc["id"], "extracted", f"{len(pages)} page(s): " + ", ".join(sorted({p['method'] for p in pages})))
    doc["stage"] = "indexing"


def run_indexing(doc):
    _maybe_fault(doc, "indexing")
    pages = [dict(page_no=r["page_no"], blocks=json.loads(r["blocks_json"]))
             for r in db.all_("SELECT page_no, blocks_json FROM pages WHERE doc_id=? ORDER BY page_no", doc["id"])]
    data = json.loads(db.one("SELECT data_json FROM extractions WHERE doc_id=?", doc["id"])["data_json"])
    chunks = search.build_chunks(pages, data, doc["filename"])
    now = time.time()
    with db.tx() as c:
        search.write_index(c, doc, chunks)
        c.execute("UPDATE documents SET status='ready', stage='done', ready_at=?, updated_at=?, lease_until=NULL, "
                  "error_stage=NULL, last_error=NULL, progress=NULL WHERE id=?", (now, now, doc["id"]))
        c.execute("UPDATE clients SET index_version=index_version+1 WHERE id=?", (doc["client_id"],))
        event(c, doc["id"], "ready", f"{len(chunks)} chunks indexed")


def process(doc):
    stage = doc["stage"]
    try:
        if doc["stage"] == "extraction":
            run_extraction(doc)
        stage = "indexing"
        run_indexing(doc)
    except extract.PermanentError as e:
        fail(doc, stage, str(e), retry=False)
    except Exception as e:  # noqa: BLE001 - everything else is treated as transient, bounded by max_attempts
        log.warning("job %s %s error: %s", doc["id"], stage, traceback.format_exc(limit=3))
        fail(doc, stage, f"{type(e).__name__}: {e}", retry=True)


def fail(doc, stage, msg, retry):
    now = time.time()
    with db.tx() as c:
        if retry and doc["attempts"] < doc["max_attempts"]:
            delay = config.RETRY_BASE_SECONDS * 2 ** (doc["attempts"] - 1)
            c.execute("UPDATE documents SET status='queued', next_run_at=?, last_error=?, error_stage=?, lease_until=NULL, "
                      "updated_at=? WHERE id=?", (now + delay, msg, stage, now, doc["id"]))
            event(c, doc["id"], "retry_scheduled", f"{stage} failed: {msg}; retry in {delay:.0f}s "
                                                   f"(attempt {doc['attempts']}/{doc['max_attempts']})")
        else:
            c.execute("UPDATE documents SET status='failed', error_stage=?, last_error=?, lease_until=NULL, updated_at=? "
                      "WHERE id=?", (stage, msg, now, doc["id"]))
            event(c, doc["id"], "failed", f"{stage}: {msg}")


def retry_failed(doc_id):
    """Manual retry: resumes at the failed stage (extraction output is kept if indexing failed)."""
    now = time.time()
    with db.tx() as c:
        n = c.execute("UPDATE documents SET status='queued', attempts=0, next_run_at=?, fault=NULL, updated_at=? "
                      "WHERE id=? AND status='failed'", (now, now, doc_id)).rowcount
        if n:
            event(c, doc_id, "queued", "manual retry")
    return bool(n)


def run_once():
    """Process one job synchronously (tests and scripts)."""
    doc = claim()
    if doc:
        process(doc)
    return doc


class WorkerPool:
    def __init__(self, n=config.WORKERS):
        self.n = n
        self.stop = threading.Event()
        self.threads = []

    def start(self):
        recover_expired_leases(cutoff=float("inf"))  # single process: anything 'processing' at boot was orphaned
        for i in range(self.n):
            t = threading.Thread(target=self.loop, name=f"worker-{i}", daemon=True)
            t.start()
            self.threads.append(t)

    def loop(self):
        last_sweep = 0
        while not self.stop.is_set():
            try:
                if time.time() - last_sweep > 30:
                    recover_expired_leases()
                    last_sweep = time.time()
                doc = claim()
                if doc:
                    process(doc)
                else:
                    self.stop.wait(0.5)
            except Exception:  # noqa: BLE001 - never let the loop die
                log.exception("worker loop error")
                self.stop.wait(1)
