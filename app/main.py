"""HTTP API + static UI. Every client-scoped route goes through core.client_for / core.doc_for."""
import json
import os
import logging
import statistics
import time
from collections import deque

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config, core, db, extract, qa, search, seed, worker

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="Practice Desk API", version="1.0")
QUERY_LAT = deque(maxlen=500)
POOL = worker.WorkerPool()


@app.on_event("startup")
def startup():
    db.init()
    seed.seed_from_env()
    if config.WORKERS > 0:
        POOL.start()


@app.exception_handler(core.Denied)
def denied(_, exc):
    return JSONResponse({"detail": str(exc) or "Not found or access denied"}, status_code=404 if not str(exc) else 401)


@app.exception_handler(core.Invalid)
def invalid(_, exc):
    return JSONResponse({"detail": str(exc)}, status_code=422)


def user(request: Request):
    auth = request.headers.get("authorization", "")
    u = core.user_for_token(auth[7:] if auth.lower().startswith("bearer ") else None)
    if not u:
        raise HTTPException(401, "Login required")
    return u


# ----------------------------------------------------------------------------- auth & tenancy
class Signup(BaseModel):
    email: str
    password: str
    name: str = ""
    firm_name: str


class Login(BaseModel):
    email: str
    password: str


@app.post("/api/auth/signup", status_code=201)
def api_signup(body: Signup):
    uid, fid = core.signup(body.email, body.password, body.name, body.firm_name)
    token, _ = core.login(body.email, body.password)
    return {"token": token, "user_id": uid, "firm_id": fid}


@app.post("/api/auth/login")
def api_login(body: Login):
    token, u = core.login(body.email, body.password)
    return {"token": token, "user": {"id": u["id"], "email": u["email"], "name": u["name"]}}


@app.post("/api/auth/logout")
def api_logout(request: Request, u=Depends(user)):
    core.logout(request.headers["authorization"][7:])
    return {"ok": True}


@app.get("/api/me")
def api_me(u=Depends(user)):
    return core.me(u)


class NewClient(BaseModel):
    name: str


class NewMember(BaseModel):
    email: str
    role: str
    name: str = ""
    password: str = ""
    client_id: str | None = None


class Assign(BaseModel):
    user_id: str


@app.post("/api/firms/{firm_id}/clients", status_code=201)
def api_create_client(firm_id: str, body: NewClient, u=Depends(user)):
    return {"id": core.create_client(u, firm_id, body.name)}


@app.get("/api/firms/{firm_id}/clients")
def api_clients(firm_id: str, u=Depends(user)):
    if not core.role_in(u["id"], firm_id):
        raise core.Denied()
    return core.accessible_clients(u, firm_id)


@app.get("/api/firms/{firm_id}/members")
def api_members(firm_id: str, u=Depends(user)):
    return core.members(u, firm_id)


@app.post("/api/firms/{firm_id}/members", status_code=201)
def api_add_member(firm_id: str, body: NewMember, u=Depends(user)):
    return {"id": core.add_member(u, firm_id, body.email, body.role, body.password or None, body.name, body.client_id)}


@app.post("/api/clients/{client_id}/assignments", status_code=201)
def api_assign(client_id: str, body: Assign, u=Depends(user)):
    core.assign(u, client_id, body.user_id)
    return {"ok": True}


@app.delete("/api/clients/{client_id}/assignments/{user_id}")
def api_unassign(client_id: str, user_id: str, u=Depends(user)):
    core.unassign(u, client_id, user_id)
    return {"ok": True}


# ----------------------------------------------------------------------------- documents
DOC_FIELDS = ("id, filename, mime, size, status, stage, attempts, max_attempts, error_stage, last_error, page_count, "
              "progress, created_at, updated_at, ready_at, client_id, firm_id")


def public_status(d):
    label = {"queued": "Queued", "processing": "Processing", "ready": "Ready", "failed": "Failed"}[d["status"]]
    if d["status"] == "processing":
        label += f" ({d['stage']}{', ' + d['progress'] if d.get('progress') else ''})"
    if d["status"] == "queued" and d.get("attempts"):
        label += f" (retry {d['attempts']}/{d['max_attempts']} pending after {d['error_stage']} error)"
    if d["status"] == "failed":
        label += f" ({d['error_stage']})"
    return dict(d, status_label=label)


@app.post("/api/clients/{client_id}/documents", status_code=202)
async def api_upload(client_id: str, files: list[UploadFile] = File(...), simulate: str = Form(""), u=Depends(user)):
    client = core.client_for(u, client_id)
    if len(files) > config.MAX_FILES_PER_BATCH:
        raise core.Invalid(f"At most {config.MAX_FILES_PER_BATCH} files per batch")
    accepted, rejected = [], []
    for f in files:
        data = await f.read(config.MAX_FILE_MB * 1024 * 1024 + 1)
        try:
            accepted.append(core.ingest(u, client, f.filename or "upload", data, simulate or None))
        except core.Invalid as e:
            rejected.append({"filename": f.filename, "reason": str(e)})
    return {"accepted": accepted, "rejected": rejected}


@app.get("/api/clients/{client_id}/documents")
def api_documents(client_id: str, u=Depends(user)):
    core.client_for(u, client_id)
    rows = db.all_(f"SELECT {DOC_FIELDS} FROM documents WHERE client_id=? ORDER BY created_at DESC", client_id)
    return [public_status(r) for r in rows]


@app.get("/api/documents/{doc_id}")
def api_document(doc_id: str, u=Depends(user)):
    d = core.doc_for(u, doc_id)
    out = public_status({k: d[k] for k in DOC_FIELDS.split(", ")})
    out["events"] = db.all_("SELECT at, event, detail FROM job_events WHERE doc_id=? ORDER BY id", doc_id)
    return out


@app.post("/api/documents/{doc_id}/retry")
def api_retry(doc_id: str, u=Depends(user)):
    core.doc_for(u, doc_id)
    if not worker.retry_failed(doc_id):
        raise core.Invalid("Only failed documents can be retried")
    return {"ok": True}


def extraction_payload(d):
    e = db.one("SELECT doc_type, data_json FROM extractions WHERE doc_id=?", d["id"])
    pages = db.all_("SELECT page_no, width, height, method, text, blocks_json, flags_json FROM pages WHERE doc_id=? "
                    "ORDER BY page_no", d["id"])
    return {
        "document": {k: d[k] for k in ("id", "filename", "mime", "status", "page_count", "client_id", "firm_id")},
        "doc_type": e["doc_type"] if e else None,
        "structured": json.loads(e["data_json"]) if e else None,
        "pages": [{"page_no": p["page_no"], "width": p["width"], "height": p["height"], "method": p["method"],
                   "transcription": p["text"], "blocks": json.loads(p["blocks_json"]), "flags": json.loads(p["flags_json"])}
                  for p in pages],
    }


@app.get("/api/documents/{doc_id}/extraction")
def api_extraction(doc_id: str, u=Depends(user)):
    d = core.doc_for(u, doc_id)
    if d["stage"] == "extraction":
        raise HTTPException(409, f"Extraction not finished (status: {d['status']})")
    return extraction_payload(d)


@app.get("/api/clients/{client_id}/export")
def api_export(client_id: str, u=Depends(user)):
    c = core.client_for(u, client_id)
    docs = db.all_("SELECT * FROM documents WHERE client_id=? AND status='ready' ORDER BY created_at", client_id)
    body = {"client": {"id": c["id"], "name": c["name"], "firm_id": c["firm_id"]}, "exported_at": time.time(),
            "documents": [extraction_payload(d) for d in docs]}
    return JSONResponse(body, headers={"Content-Disposition": f'attachment; filename="{c["id"]}-export.json"'})


@app.get("/api/documents/{doc_id}/file")
def api_file(doc_id: str, u=Depends(user)):
    d = core.doc_for(u, doc_id)
    return FileResponse(d["storage_path"], media_type=d["mime"], filename=d["filename"])


@app.get("/api/documents/{doc_id}/pages/{page_no}/image")
def api_page_image(doc_id: str, page_no: int, hl: str = "", crop: int = 0, u=Depends(user)):
    d = core.doc_for(u, doc_id)
    box = None
    if hl:
        try:
            box = [float(x) for x in hl.split(",")][:4]
            assert len(box) == 4
        except Exception:
            raise core.Invalid("hl must be x0,y0,x1,y1")
    try:
        png = extract.render_page(d["storage_path"], d["mime"], page_no, box, crop=bool(crop))
    except (ValueError, extract.PermanentError) as e:
        raise core.Invalid(str(e))
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})


# ----------------------------------------------------------------------------- search & chat
class Ask(BaseModel):
    question: str
    document_ids: list[str] | None = None


def run_query(u, client_id, body: Ask):
    c = core.client_for(u, client_id)
    q = body.question.strip()[:1000]
    if not q:
        raise core.Invalid("Question is empty")
    doc_ids = None
    if body.document_ids:
        doc_ids = [d["id"] for d in (core.doc_for(u, i) for i in body.document_ids) if d["client_id"] == client_id]
        if len(doc_ids) != len(body.document_ids):
            raise core.Denied()
    t0 = time.time()
    mode = f"llm:{config.LLM_MODEL}" if config.LLM_API_KEY else "extractive"
    key = search.CACHE.key(c["firm_id"], client_id, q, doc_ids, c["index_version"], mode)
    res = search.CACHE.get(key)
    cache_status = "hit" if res else "miss"
    if res is None:
        res = qa.answer(client_id, q, doc_ids)
        search.CACHE.put(key, res)
    counts = {r["status"]: r["n"] for r in db.all_("SELECT status, COUNT(*) n FROM documents WHERE client_id=? "
                                                     "GROUP BY status", client_id)}
    ms = round((time.time() - t0) * 1000, 1)
    QUERY_LAT.append(ms)
    return dict(res, cache={"status": cache_status, "key": key, "index_version": c["index_version"]},
                index={"ready": counts.get("ready", 0), "pending": counts.get("queued", 0) + counts.get("processing", 0),
                       "failed": counts.get("failed", 0)}, took_ms=ms)


@app.post("/api/clients/{client_id}/search")
def api_search(client_id: str, body: Ask, u=Depends(user)):
    core.client_for(u, client_id)
    rows, _ = search.search(client_id, body.question, body.document_ids)
    return [{k: r[k] for k in ("doc_id", "filename", "page_no", "bbox", "kind", "section", "text", "ctx_before",
                               "ctx_after", "coverage", "score", "matched")} for r in rows]


@app.post("/api/clients/{client_id}/chat")
def api_chat(client_id: str, body: Ask, u=Depends(user)):
    res = run_query(u, client_id, body)
    now = time.time()
    with db.tx() as c:
        c.execute("INSERT INTO chat_messages(client_id,user_id,role,content,payload_json,created_at) VALUES(?,?,?,?,?,?)",
                  (client_id, u["id"], "user", body.question, json.dumps({"document_ids": body.document_ids}), now))
        c.execute("INSERT INTO chat_messages(client_id,user_id,role,content,payload_json,created_at) VALUES(?,?,?,?,?,?)",
                  (client_id, u["id"], "assistant", res["answer"], json.dumps(res), now))
    return res


@app.get("/api/clients/{client_id}/chat")
def api_chat_history(client_id: str, u=Depends(user)):
    core.client_for(u, client_id)
    rows = db.all_("SELECT role, content, payload_json, created_at FROM chat_messages WHERE client_id=? AND user_id=? "
                   "ORDER BY id DESC LIMIT 100", client_id, u["id"])
    return [dict(r, payload=json.loads(r.pop("payload_json") or "null")) for r in reversed(rows)]


@app.get("/api/metrics")
def api_metrics(u=Depends(user)):
    """Backlog and query signals (global counts carry no tenant data; per-firm only for the caller's firms)."""
    now = time.time()
    q = db.one("SELECT COUNT(*) n, MIN(created_at) oldest FROM documents WHERE status='queued'")
    lat = sorted(QUERY_LAT)
    firms = [f["id"] for f in core.me(u)["firms"]]
    per_firm = db.all_(f"SELECT firm_id, status, COUNT(*) n FROM documents WHERE firm_id IN ({','.join('?' * len(firms))}) "
                       "GROUP BY firm_id, status", *firms) if firms else []
    return {
        "queue_depth": q["n"], "oldest_queued_age_s": round(now - q["oldest"], 1) if q["oldest"] else 0,
        "processing": db.one("SELECT COUNT(*) n FROM documents WHERE status='processing'")["n"],
        "failed_last_hour": db.one("SELECT COUNT(*) n FROM documents WHERE status='failed' AND updated_at>?", now - 3600)["n"],
        "ocr": {"regions": extract.OCR_STATS["pages"],
                "avg_seconds": round(extract.OCR_STATS["seconds"] / max(extract.OCR_STATS["pages"], 1), 2)},
        "query_ms": {"n": len(lat), "p50": statistics.median(lat) if lat else None,
                     "p95": lat[int(len(lat) * 0.95) - 1] if len(lat) >= 20 else (lat[-1] if lat else None)},
        "answer_cache": {"hits": search.CACHE.hits, "misses": search.CACHE.misses, "entries": len(search.CACHE.data)},
        "my_firms": per_firm,
    }


@app.get("/api/health")
def health():
    return {"ok": True, "rev": os.getenv("RENDER_GIT_COMMIT", "")[:7]}  # which build is live


app.mount("/", StaticFiles(directory=config.ROOT / "static", html=True), name="static")
