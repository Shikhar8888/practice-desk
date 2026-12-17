"""Background processing: ack without waiting, status transitions, dedup, retries, recovery."""
import time
from pathlib import Path

from app import db, search, worker
from conftest import drain

FIX = Path(__file__).resolve().parent.parent / "fixtures"


def upload(client, h, cid, name, data, simulate=""):
    return client.post(f"/api/clients/{cid}/documents", headers=h, files=[("files", (name, data))],
                       data={"simulate": simulate})


def events(did):
    return [e["event"] for e in db.all_("SELECT event FROM job_events WHERE doc_id=? ORDER BY id", did)]


def test_upload_acknowledged_before_processing(client, ids, h):
    cid = ids["clients"]["Meridian Venue Works"]
    r = upload(client, h["owner"], cid, "note.pdf", (FIX / "cedar_fulfilment/polar_route_service_notice.pdf").read_bytes())
    assert r.status_code == 202
    doc = r.json()["accepted"][0]
    assert doc["status"] == "queued" and doc["id"].startswith("doc_")
    assert client.get(f"/api/documents/{doc['id']}", headers=h["owner"]).json()["status_label"] == "Queued"
    drain()
    assert events(doc["id"]) == ["queued", "processing", "extracted", "ready"]


def test_same_bytes_dedup_and_same_name_new_doc(client, ids, h):
    cid = ids["clients"]["Juniper Transit"]
    data = (FIX / "juniper_transit/kaveri_steel_invoice_text.pdf").read_bytes()
    before = db.one("SELECT COUNT(*) n FROM chunks WHERE client_id=?", cid)["n"]
    r = upload(client, h["owner"], cid, "renamed-copy.pdf", data).json()["accepted"][0]
    assert r["duplicate"] is True and r["id"] == ids["docs"]["kaveri_steel_invoice_text.pdf"]
    drain()
    assert db.one("SELECT COUNT(*) n FROM chunks WHERE client_id=?", cid)["n"] == before
    hits = client.post(f"/api/clients/{cid}/search", headers=h["owner"], json={"question": "Binding wire 18G"}).json()
    assert len([x for x in hits if "Binding wire" in x["text"] and x["kind"] == "table_row"]) == 1
    # same filename, different bytes: a different document
    other = (FIX / "juniper_transit/kaveri_credit_note.pdf").read_bytes() + b"\n%extra"
    r2 = upload(client, h["owner"], cid, "kaveri_steel_invoice_text.pdf", other).json()["accepted"][0]
    assert r2["duplicate"] is False and r2["id"] != r["id"]
    drain()


def test_dedup_is_per_workspace(client, ids, h):
    data = (FIX / "juniper_transit/kaveri_credit_note.pdf").read_bytes()
    r = upload(client, h["owner"], ids["clients"]["Meridian Venue Works"], "cn.pdf", data).json()["accepted"][0]
    assert r["duplicate"] is False
    drain()


def test_transient_failure_retries_then_ready(client, ids, h):
    cid = ids["clients"]["Meridian Venue Works"]
    data = (FIX / "cedar_fulfilment/polar_route_service_notice.pdf").read_bytes() + b"\n%v2"
    did = upload(client, h["owner"], cid, "notice-v2.pdf", data, "transient_indexing").json()["accepted"][0]["id"]
    drain()
    d = db.one("SELECT * FROM documents WHERE id=?", did)
    assert d["status"] == "ready" and d["attempts"] == 2
    assert events(did) == ["queued", "processing", "extracted", "retry_scheduled", "processing", "ready"]
    # extraction ran once: the retry resumed at indexing
    assert events(did).count("extracted") == 1


def test_permanent_failure_is_bounded_and_marks_stage(client, ids, h):
    cid = ids["clients"]["Meridian Venue Works"]
    data = (FIX / "cedar_fulfilment/polar_route_service_notice.pdf").read_bytes() + b"\n%v3"
    did = upload(client, h["owner"], cid, "notice-v3.pdf", data, "permanent_indexing").json()["accepted"][0]["id"]
    drain()
    d = db.one("SELECT * FROM documents WHERE id=?", did)
    assert d["status"] == "failed" and d["error_stage"] == "indexing" and d["attempts"] == 3
    assert db.one("SELECT COUNT(*) n FROM chunks WHERE doc_id=?", did)["n"] == 0  # never searchable
    assert db.one("SELECT COUNT(*) n FROM pages WHERE doc_id=?", did)["n"] == 1   # extraction output kept
    # manual retry (fault cleared) resumes at indexing and succeeds
    assert client.post(f"/api/documents/{did}/retry", headers=h["owner"]).status_code == 200
    drain()
    assert db.one("SELECT status FROM documents WHERE id=?", did)["status"] == "ready"


def test_broken_file_fails_without_blocking_others(client, ids, h):
    d = db.one("SELECT * FROM documents WHERE filename='damaged_scan.pdf'")
    assert d["status"] == "failed" and d["error_stage"] == "extraction" and d["attempts"] == 1  # permanent: no retries
    others = db.all_("SELECT status FROM documents WHERE client_id=? AND filename<>'damaged_scan.pdf'", d["client_id"])
    assert others and all(o["status"] == "ready" for o in others)


def test_rejects_unsupported_and_empty(client, ids, h):
    cid = ids["clients"]["Juniper Transit"]
    r = client.post(f"/api/clients/{cid}/documents", headers=h["owner"],
                    files=[("files", ("x.docx", b"PK\x03\x04 fake")), ("files", ("e.pdf", b""))]).json()
    assert r["accepted"] == [] and len(r["rejected"]) == 2
    assert "only PDF, PNG and JPEG" in r["rejected"][0]["reason"]


def test_reindex_is_idempotent(client, ids):
    did = ids["docs"]["master_logistics_agreement_24p.pdf"]
    doc = db.one("SELECT * FROM documents WHERE id=?", did)
    n = db.one("SELECT COUNT(*) n FROM chunks WHERE doc_id=?", did)["n"]
    worker.run_indexing(dict(doc, fault=None))
    worker.run_indexing(dict(doc, fault=None))
    assert db.one("SELECT COUNT(*) n FROM chunks WHERE doc_id=?", did)["n"] == n
    assert db.one("SELECT COUNT(*) n FROM chunk_fts WHERE rowid IN (SELECT id FROM chunks WHERE doc_id=?)", did)["n"] == n


def test_expired_lease_requeued_after_crash(client, ids, h):
    cid = ids["clients"]["Meridian Venue Works"]
    data = (FIX / "cedar_fulfilment/polar_route_service_notice.pdf").read_bytes() + b"\n%v4"
    did = upload(client, h["owner"], cid, "notice-v4.pdf", data).json()["accepted"][0]["id"]
    doc = worker.claim()  # a worker claims it ... and "dies"
    assert doc["id"] == did
    with db.tx() as c:
        c.execute("UPDATE documents SET lease_until=? WHERE id=?", (time.time() - 1, did))
    assert worker.recover_expired_leases() == 1
    assert db.one("SELECT status FROM documents WHERE id=?", did)["status"] == "queued"
    drain()
    assert db.one("SELECT status, attempts FROM documents WHERE id=?", did) == {"status": "ready", "attempts": 2}


def test_processing_doc_not_searchable_until_ready(client, ids, h):
    cid = ids["clients"]["Juniper Transit"]
    did = ids["docs"]["kaveri_steel_invoice_text.pdf"]
    with db.tx() as c:
        c.execute("UPDATE documents SET status='processing' WHERE id=?", (did,))
    try:
        hits = search.search(cid, "Binding wire 18G")[0]
        assert not any(x["doc_id"] == did for x in hits)
    finally:
        with db.tx() as c:
            c.execute("UPDATE documents SET status='ready' WHERE id=?", (did,))


def test_fair_claim_prefers_firm_with_nothing_running(client, ids, h):
    """Firm A has a job running; a queued job from firm B is claimed before A's next one."""
    a = ids["clients"]["Juniper Transit"]
    b = ids["clients"]["Cedar Fulfilment"]
    pdf = (FIX / "cedar_fulfilment/polar_route_service_notice.pdf").read_bytes()
    a1 = upload(client, h["owner"], a, "a1.pdf", pdf + b"%a1").json()["accepted"][0]["id"]
    a2 = upload(client, h["owner"], a, "a2.pdf", pdf + b"%a2").json()["accepted"][0]["id"]
    b1 = upload(client, h["kiran"], b, "b1.pdf", pdf + b"%b1").json()["accepted"][0]["id"]
    first = worker.claim()
    assert first["id"] == a1
    second = worker.claim()  # PER_FIRM_CONCURRENCY=1: firm A is capped, firm B goes next
    assert second["id"] == b1
    worker.process(first)
    worker.process(second)
    drain()
    assert db.one("SELECT status FROM documents WHERE id=?", a2)["status"] == "ready"
