"""Retrieval quality, honest no-answer, conflicts, tenant-scoped answers and cache reuse/invalidation."""
from pathlib import Path

from conftest import drain

FIX = Path(__file__).resolve().parent.parent / "fixtures"
STEEL = "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer?"


def ask(client, h, cid, q, docs=None):
    r = client.post(f"/api/clients/{cid}/chat", headers=h, json={"question": q, "document_ids": docs})
    assert r.status_code == 200, r.text
    return r.json()


def test_buried_clause_found_with_page(client, h, ids):
    r = ask(client, h["kiran"], ids["clients"]["Cedar Fulfilment"],
            "What is the claim deadline for a delayed temperature-controlled shipment?")
    c1 = r["citations"][0]
    assert c1["page"] == 15 and "72 hours" in c1["text"] and c1["section"].startswith("14.")
    assert c1["context_before"]  # surrounding clause returned as context, not the whole agreement
    assert len(c1["text"]) < 600


def test_conflict_between_notice_and_agreement_shown(client, h, ids):
    r = ask(client, h["kiran"], ids["clients"]["Cedar Fulfilment"],
            "What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a "
            "different deadline, or does the agreement supply it?")
    assert r["conflict"] is True
    assert "72 hours" in r["answer"] and "7 days" in r["answer"] and "does not amend" in r["answer"]
    assert {c["filename"] for c in r["citations"]} >= {"master_logistics_agreement_24p.pdf", "polar_route_service_notice.pdf"}


def test_unanswerable_says_not_found(client, h, ids):
    r = ask(client, h["kiran"], ids["clients"]["Cedar Fulfilment"],
            "What is the penalty for late payment of invoices under the agreement?")
    assert r["status"] == "not_found" and r["answer"].startswith("Not found in the indexed documents")
    assert r["citations"] == []


def test_steel_question_differs_by_workspace(client, h, ids):
    m = ask(client, h["vikram"], ids["clients"]["Meridian Venue Works"], STEEL)
    j = ask(client, h["asha"], ids["clients"]["Juniper Transit"], STEEL)
    assert "Orion Metals Distribution Pvt Ltd" in m["answer"] and "Arcadia Steel Works Limited" in m["answer"]
    assert "24AADCA8890P1Z3" in m["answer"] and "Arcadia Steel Traders" in m["answer"]  # near-miss shown as not used
    files = {c["filename"] for c in m["citations"]}
    assert {"orion_metals_steel_invoice.pdf", "arcadia_gst_registration.pdf"} <= files  # bill and registration cited separately
    assert "Kaveri Steel Traders" in j["answer"] and "Orion" not in j["answer"]
    assert "no indexed document states who manufactured" in j["answer"]  # no seller->manufacturer inference
    assert all(c["filename"] not in files for c in j["citations"])


def test_timber_supplier_gstin_from_scanned_bill(client, h, ids):
    r = ask(client, h["asha"], ids["clients"]["Juniper Transit"],
            "Who supplied our steel stock, timber and safety shoes? What GSTIN is listed for the timber supplier?")
    for name in ("Kaveri Steel Traders", "Western Ghats Timber Co", "SureStep Safety Gear LLP", "29AAKFW5521M1Z8"):
        assert name in r["answer"]
    assert "SureStep" not in r["answer"].split("**steel stock**")[1].split("**timber**")[0]  # steel-toe shoes are not steel stock


def test_single_document_scope(client, h, ids):
    cid = ids["clients"]["Cedar Fulfilment"]
    notice = ids["docs"]["polar_route_service_notice.pdf"]
    r = ask(client, h["kiran"], cid, "What is the claim deadline for delayed shipments?", [notice])
    assert {c["doc_id"] for c in r["citations"]} == {notice}


def test_repeat_query_reuses_then_invalidates_on_new_ready_doc(client, h, ids):
    cid = ids["clients"]["Cedar Fulfilment"]
    q = "How long are data-logger records kept?"
    a = ask(client, h["kiran"], cid, q)
    b = ask(client, h["kiran"], cid, "  how long are DATA-LOGGER records kept ")  # normalised to the same key
    assert a["cache"]["status"] == "miss" and b["cache"]["status"] == "hit" and a["cache"]["key"] == b["cache"]["key"]
    assert "12 months" in a["answer"]
    # a new document becomes Ready -> index_version bumps -> fresh computation that can see it
    data = (FIX / "juniper_transit/kaveri_credit_note.pdf").read_bytes()
    client.post(f"/api/clients/{cid}/documents", headers=h["kiran"], files=[("files", ("cn.pdf", data))])
    drain()
    c = ask(client, h["kiran"], cid, q)
    assert c["cache"]["status"] == "miss" and c["cache"]["index_version"] > a["cache"]["index_version"]
    # a changed document filter is a different key
    d = ask(client, h["kiran"], cid, q, [ids["docs"]["master_logistics_agreement_24p.pdf"]])
    assert d["cache"]["status"] == "miss"


def test_cache_is_scoped_per_workspace(client, h, ids):
    m = ask(client, h["vikram"], ids["clients"]["Meridian Venue Works"], "Who supplied our steel?")
    j = ask(client, h["asha"], ids["clients"]["Juniper Transit"], "Who supplied our steel?")
    assert m["cache"]["key"] != j["cache"]["key"] and j["cache"]["status"] == "miss"
    assert "Kaveri" in j["answer"] and "Kaveri" not in m["answer"]


def test_chat_history_is_per_client(client, h, ids):
    hist = client.get(f"/api/clients/{ids['clients']['Juniper Transit']}/chat", headers=h["asha"]).json()
    assert hist and all("Orion" not in m["content"] for m in hist)


def test_same_steel_wording_works_in_both_workspaces(client, h, ids):
    q = "Who supplied our steel stock?"  # Juniper's line says "steel stock", Meridian's does not
    m = ask(client, h["vikram"], ids["clients"]["Meridian Venue Works"], q)
    j = ask(client, h["asha"], ids["clients"]["Juniper Transit"], q)
    assert "Orion Metals Distribution Pvt Ltd" in m["answer"] and "Kaveri" not in m["answer"]
    assert "Kaveri Steel Traders" in j["answer"] and "Orion" not in j["answer"]
