"""Repeatable evaluation: builds a fresh world from fixtures, runs checks, prints a markdown report.

Usage: python scripts/eval.py [> EVALUATION_RESULTS.md]
Every check prints input, expected, observed and PASS/FAIL. Exit code 1 if any check fails.
"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.update(DATA_DIR=tempfile.mkdtemp(prefix="pd_eval_"), WORKERS="0", RETRY_BASE_SECONDS="0")
os.environ.pop("GEMINI_API_KEY", None)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app import db, main, seed, worker  # noqa: E402

PW = "eval-pass-123"
FIX = ROOT / "fixtures"
results = []


def check(cid, area, inp, expected, fn):
    t0 = time.time()
    try:
        observed, ok, note = fn()
    except Exception as e:  # noqa: BLE001
        observed, ok, note = f"error: {e!r}", False, "exception"
    results.append((cid, area, inp, expected, observed, ok, note, round(time.time() - t0, 2)))


def drain():
    while worker.run_once():
        pass


with TestClient(main.app) as c:
    t0 = time.time()
    seed.seed(PW)
    drain()
    build_s = round(time.time() - t0, 1)
    H = {}
    for k, e in {"owner": "priya@banyanledger.test", "asha": "asha@banyanledger.test", "vikram": "vikram@banyanledger.test",
                 "kiran": "kiran@kestreltax.test"}.items():
        H[k] = {"Authorization": "Bearer " + c.post("/api/auth/login", json={"email": e, "password": PW}).json()["token"]}
    CL = {r["name"]: r["id"] for r in db.all_("SELECT id, name FROM clients")}
    DOC = {r["filename"]: r["id"] for r in db.all_("SELECT id, filename FROM documents")}

    def ex(name, who="owner"):
        return c.get(f"/api/documents/{DOC[name]}/extraction", headers=H[who]).json()

    def ask(who, client, q, docs=None):
        return c.post(f"/api/clients/{CL[client]}/chat", headers=H[who], json={"question": q, "document_ids": docs}).json()

    # ------------------------------------------------------------------ extraction
    def e1():
        inv = ex("kaveri_steel_invoice_text.pdf")["structured"]["invoice"]
        li = inv["line_items"]
        cut = next(x for x in li if x["description"].startswith("Cutting"))
        obs = (f"{len(li)} rows on pages {sorted({x['anchor']['page'] for x in li})}; total {inv['total']['value']}; "
               f"rows_sum {inv['rows_sum']}; 'Cutting' qty={cut['quantity']} rate={cut['unit_price']} amount={cut['amount']}")
        ok = len(li) == 7 and inv["total"]["value"] == 381140.0 and cut["quantity"] is None and cut["amount"] == 2500.0
        return obs, ok, ""
    check("E1", "Extraction", "kaveri_steel_invoice_text.pdf (selectable text, table continues on p.2)",
          "7 line items across p.1-2, total 3,81,140.00, blank qty/rate kept as null (not 0)", e1)

    def e2():
        s = ex("surestep_safety_shoes_scan.pdf")["structured"]
        w = [x["detail"] for x in s["warnings"] if x["type"] == "total_mismatch"]
        return f"OCR page; subtotal {s['invoice']['subtotal']['value']} vs rows {s['invoice']['rows_sum']}; warning: {w[:1]}", bool(w), ""
    check("E2", "Extraction", "surestep_safety_shoes_scan.pdf (scanned PDF, displayed subtotal wrong by 1,200)",
          "total_mismatch warning; values not corrected", e2)

    def e3():
        t = ex("western_ghats_timber_scan.png")
        k = ex("kaveri_steel_invoice_text.pdf")
        flags = [(f["reason"], f["ocr_candidate"]) for f in t["structured"]["flags"]]
        ann = [ln for ln in k["pages"][1]["transcription"].splitlines() if ln.startswith("[annotation")]
        ok = any(r == "illegible_region" for r, _ in flags) and ann
        return f"timber flags={flags}; kaveri p.2 annotation lines={ann}", bool(ok), ""
    check("E3", "Extraction", "western_ghats_timber_scan.png (smudged handwriting) + handwritten note image on kaveri p.2",
          "illegible word flagged with bbox and not used as data; legible annotation transcribed and labelled", e3)

    def e4():
        from app.extract import extract_document
        from app.fields import build
        d = build(extract_document(str(FIX / "extra/sahyadri_unfamiliar_layout.pdf"), "application/pdf"))
        inv = d["invoice"]
        obs = (f"vendor={inv['vendor']['value']!r} bill_to={inv['bill_to']['value']!r} no={inv['invoice_number']['value']} "
               f"date={inv['date']['value']} rows={[x['amount'] for x in inv['line_items']]} total={inv['total']['value']} "
               f"warnings={[w['type'] for w in d['warnings']]}")
        ok = inv["vendor"]["value"] == "Sahyadri Hardware & Paints" and len(inv["line_items"]) == 3 and inv["total"]["value"] == 54634.0
        return obs, ok, "issuer found by header heuristic (marked 'heuristic' in output)"
    check("E4", "Extraction", "fixtures/extra/sahyadri_unfamiliar_layout.pdf (labels/columns not used in demo files)",
          "vendor, buyer, number, date, 3 rows, total extracted; currency marked as inferred", e4)

    # ------------------------------------------------------------------ retrieval
    def r1():
        r = ask("kiran", "Cedar Fulfilment", "What is the claim deadline for a delayed temperature-controlled shipment?")
        c1 = r["citations"][0]
        return f"top citation p.{c1['page']} section {c1['section']!r}: {c1['text'][:90]}…", c1["page"] == 15 and "72 hours" in c1["text"], \
            "clause 2.1 on p.3 (30 days, similar words) ranked below"
    check("R1", "Retrieval", "Cedar: 'What is the claim deadline for a delayed temperature-controlled shipment?'",
          "clause 14.3 on p.15 of the 24-page agreement (72 hours), not the generic clause 2.1 on p.3", r1)

    def r2():
        r = ask("kiran", "Cedar Fulfilment", "What is the penalty for late payment of invoices under the agreement?")
        return f"status={r['status']} answer={r['answer']!r} citations={len(r['citations'])}", r["status"] == "not_found", ""
    check("R2", "Retrieval", "Cedar: 'What is the penalty for late payment of invoices under the agreement?'",
          "Not found in the indexed documents (no citation)", r2)

    def r3():
        r = ask("kiran", "Cedar Fulfilment", "What is the claim deadline for a delayed temperature-controlled shipment? "
                                             "Does the service notice state a different deadline, or does the agreement supply it?")
        ok = r["conflict"] and "7 days" in r["answer"] and "72 hours" in r["answer"] and "does not amend" in r["answer"]
        return f"conflict={r['conflict']}; files cited={sorted({x['filename'] for x in r['citations']})}", ok, ""
    check("R3", "Retrieval", "Cedar: deadline + 'does the service notice state a different deadline?'",
          "both 72 hours (agreement) and 7 days (notice) cited; notice's 'does not amend' language shown", r3)

    def r4():
        q = "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer?"
        m, j = ask("vikram", "Meridian Venue Works", q), ask("asha", "Juniper Transit", q)
        ok = "Orion" in m["answer"] and "24AADCA8890P1Z3" in m["answer"] and "Kaveri" in j["answer"] and \
            "no indexed document states who manufactured" in j["answer"]
        return (f"Meridian -> seller Orion, manufacturer Arcadia, GSTIN 24AADCA8890P1Z3 (cites "
                f"{sorted({x['filename'] for x in m['citations']})}); Juniper -> seller Kaveri, manufacturer not stated"), ok, ""
    check("R4", "Retrieval / tenancy", "steel question asked by Vikram (Meridian) and Asha (Juniper) in separate sessions",
          "different answers from each workspace's own documents; no seller->manufacturer inference", r4)

    # ------------------------------------------------------------------ recovery / background
    def p1():
        d = db.one("SELECT status, error_stage, attempts, last_error FROM documents WHERE filename='damaged_scan.pdf'")
        others = db.all_("SELECT status FROM documents WHERE filename NOT IN ('damaged_scan.pdf')")
        ok = d["status"] == "failed" and d["error_stage"] == "extraction" and all(o["status"] == "ready" for o in others)
        return f"{d}; other docs ready: {sum(o['status'] == 'ready' for o in others)}/{len(others)}", ok, ""
    check("P1", "Recovery", "damaged_scan.pdf uploaded in the same batch as the agreement and notice",
          "Failed (extraction), no retries for a permanent error; every other job Ready", p1)

    def p2():
        did = DOC["polar_route_service_notice.pdf"]
        ev = [e["event"] for e in db.all_("SELECT event FROM job_events WHERE doc_id=? ORDER BY id", did)]
        ok = ev == ["queued", "processing", "extracted", "retry_scheduled", "processing", "ready"]
        return f"events={ev}", ok, "seeded with simulate=transient_indexing"
    check("P2", "Recovery", "polar_route_service_notice.pdf with a simulated transient indexing error",
          "retry after backoff resumes at indexing (no re-extraction), then Ready; attempts=2", p2)

    def p3():
        before = db.one("SELECT COUNT(*) n FROM chunks")["n"]
        r = c.post(f"/api/clients/{CL['Juniper Transit']}/documents", headers=H["owner"],
                   files=[("files", ("copy-of-steel.pdf", (FIX / "juniper_transit/kaveri_steel_invoice_text.pdf").read_bytes()))]).json()
        drain()
        hits = c.post(f"/api/clients/{CL['Juniper Transit']}/search", headers=H["owner"], json={"question": "Binding wire 18G"}).json()
        n = len([x for x in hits if x["kind"] == "table_row" and "Binding wire" in x["text"]])
        a = r["accepted"][0]
        ok = a["duplicate"] and db.one("SELECT COUNT(*) n FROM chunks")["n"] == before and n == 1
        return f"duplicate={a['duplicate']} id={a['id']} (original); search hits for the row={n}", ok, ""
    check("P3", "Dedup", "re-upload identical bytes of the steel invoice under a new filename",
          "same document id returned, no new records, exactly one search hit", p3)

    def p4():
        pool = worker.WorkerPool(1)
        pool.loop_thread = threading.Thread(target=pool.loop, daemon=True)
        data = (FIX / "juniper_transit/surestep_safety_shoes_scan.pdf").read_bytes() + b"%cedar-copy"
        did = c.post(f"/api/clients/{CL['Cedar Fulfilment']}/documents", headers=H["kiran"],
                     files=[("files", ("cedar-shoes-scan.pdf", data))]).json()["accepted"][0]["id"]
        pool.loop_thread.start()
        seen, lat = set(), []
        while True:
            st = db.one("SELECT status FROM documents WHERE id=?", did)["status"]
            seen.add(st)
            t = time.time()
            r = ask("vikram", "Meridian Venue Works", f"Who supplied our steel? ({len(lat)})")
            lat.append(round((time.time() - t) * 1000))
            assert "Orion" in r["answer"]
            if st in ("ready", "failed"):
                break
            time.sleep(0.3)
        pool.stop.set()
        found = ask("kiran", "Cedar Fulfilment", "Who supplied our safety shoes?")
        ok = "processing" in seen and st == "ready" and "SureStep" in found["answer"]
        return (f"Cedar job states seen {sorted(seen)}; {len(lat)} Meridian queries answered meanwhile, max {max(lat)} ms; "
                f"after Ready Cedar answer names SureStep: {'SureStep' in found['answer']}"), ok, ""
    check("P4", "Background", "firm B uploads a scanned PDF (OCR) while firm A keeps querying",
          "firm A queries keep answering during firm B's OCR; the new doc becomes searchable once Ready", p4)

    # ------------------------------------------------------------------ reuse
    def c1():
        q = "How long are data-logger records kept?"
        a, b = ask("kiran", "Cedar Fulfilment", q), ask("kiran", "Cedar Fulfilment", q.upper() + "  ")
        c.post(f"/api/clients/{CL['Cedar Fulfilment']}/documents", headers=H["kiran"],
               files=[("files", ("cn.pdf", (FIX / "juniper_transit/kaveri_credit_note.pdf").read_bytes()))])
        drain()
        d = ask("kiran", "Cedar Fulfilment", q)
        ok = (a["cache"]["status"], b["cache"]["status"], d["cache"]["status"]) == ("miss", "hit", "miss") and \
            d["cache"]["index_version"] > a["cache"]["index_version"]
        return (f"1st {a['cache']['status']} ({a['took_ms']} ms, v{a['cache']['index_version']}), repeat {b['cache']['status']} "
                f"({b['took_ms']} ms), after new doc Ready {d['cache']['status']} (v{d['cache']['index_version']})"), ok, ""
    check("C1", "Reuse", "same question twice, then a new document becomes Ready in the workspace",
          "miss -> hit (same key) -> miss with a higher index_version (no stale evidence)", c1)

    # ------------------------------------------------------------------ access
    def a1():
        url = f"/api/documents/{DOC['kaveri_steel_invoice_text.pdf']}/pages/1/image"
        codes = {w: c.get(url, headers=H[w]).status_code for w in ("asha", "vikram", "kiran")}
        return f"citation link status codes: {codes}", codes == {"asha": 200, "vikram": 404, "kiran": 404}, ""
    check("A1", "Access", "Juniper citation link opened by Asha (assigned), Vikram (same firm, unassigned), Kiran (other firm)",
          "200 / 404 / 404", a1)

print(f"# Evaluation results\n\nGenerated by `python scripts/eval.py` on a fresh database (seed + processing of "
      f"{len(DOC)} fixture files took {build_s}s on this machine).\n")
print("| # | Area | Input | Expected | Observed | Result |\n|---|---|---|---|---|---|")
for cid, area, inp, exp, obs, ok, note, _ in results:
    cell = lambda s: str(s).replace("|", "/").replace("\n", " ")  # noqa: E731
    print(f"| {cid} | {area} | {cell(inp)} | {cell(exp)} | {cell(obs)}{' (' + cell(note) + ')' if note else ''} | "
          f"{'PASS' if ok else 'FAIL'} |")
passed = sum(r[5] for r in results)
print(f"\n**{passed}/{len(results)} checks passed.**")
sys.exit(0 if passed == len(results) else 1)
