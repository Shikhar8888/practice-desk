"""Extraction output: structure, missing-vs-zero, mismatch reporting, flags, anchors."""


def ex(client, h, ids, name, who="owner"):
    r = client.get(f"/api/documents/{ids['docs'][name]}/extraction", headers=h[who])
    assert r.status_code == 200
    return r.json()


def test_text_invoice_rows_across_pages(client, h, ids):
    e = ex(client, h, ids, "kaveri_steel_invoice_text.pdf")
    inv = e["structured"]["invoice"]
    assert inv["vendor"]["value"] == "Kaveri Steel Traders"
    assert inv["invoice_number"]["value"] == "KST/2026-27/0418"
    assert inv["date"]["value"] == "2026-11-14" and inv["currency"]["value"] == "INR"
    assert len(inv["line_items"]) == 7
    assert {li["anchor"]["page"] for li in inv["line_items"]} == {1, 2}  # table continued onto page 2
    charges = next(li for li in inv["line_items"] if li["description"].startswith("Cutting"))
    assert charges["quantity"] is None and charges["unit_price"] is None and charges["amount"] == 2500.0  # missing != 0
    assert inv["total"]["value"] == 381140.0 and inv["rows_sum"] == 323000.0
    assert not [w for w in e["structured"]["warnings"] if w["type"] == "total_mismatch"]
    for li in inv["line_items"]:
        assert li["anchor"]["bbox"] and li["anchor"]["page"] >= 1


def test_scanned_invoice_mismatch_reported_not_corrected(client, h, ids):
    e = ex(client, h, ids, "surestep_safety_shoes_scan.pdf")
    assert e["pages"][0]["method"] == "ocr"
    inv = e["structured"]["invoice"]
    assert inv["subtotal"]["value"] == 103200.0 and inv["rows_sum"] == 102000.0
    mm = [w for w in e["structured"]["warnings"] if w["type"] == "total_mismatch"]
    assert mm and "1,200.00" in mm[0]["detail"]


def test_scanned_png_flags_unclear_regions(client, h, ids):
    e = ex(client, h, ids, "western_ghats_timber_scan.png")
    s = e["structured"]
    assert s["invoice"]["vendor_gstin"]["value"] == "29AAKFW5521M1Z8"
    reasons = {f["reason"] for f in s["flags"]}
    assert "illegible_region" in reasons  # the smudged handwritten word
    assert "[ILLEGIBLE REGION - flagged for review]" in e["pages"][0]["transcription"]
    for f in s["flags"]:
        assert f["page"] == 1 and len(f["bbox"]) == 4


def test_mixed_page_handwritten_annotation(client, h, ids):
    e = ex(client, h, ids, "kaveri_steel_invoice_text.pdf")
    p2 = e["pages"][1]
    assert p2["method"] == "mixed"
    assert "[annotation, OCR of image region" in p2["transcription"] and "NEFT" in p2["transcription"]


def test_handwritten_note_illegible_word_flagged(client, h, ids):
    e = ex(client, h, ids, "handwritten_site_note.jpg")
    t = e["pages"][0]["transcription"]
    assert "Orion" in t and "channels short" in t
    assert any(f["reason"] == "illegible_region" for f in e["structured"]["flags"])


def test_registration_and_register(client, h, ids):
    reg = ex(client, h, ids, "arcadia_gst_registration.pdf")["structured"]
    p = next(x for x in reg["parties"] if x["role"] == "gst_registrant")
    assert (p["name"], p["gstin"]) == ("Arcadia Steel Works Limited", "24AADCA8890P1Z3")
    rg = ex(client, h, ids, "vendor_register_173_rows.pdf")["structured"]
    assert rg["doc_type"] == "register"
    assert sum(1 for x in rg["parties"] if x["role"] == "register_entry") == 173


def test_two_column_reading_order(client, h, ids):
    e = ex(client, h, ids, "master_logistics_agreement_24p.pdf", "kiran")  # firm B's document
    assert len(e["pages"]) == 24
    t = e["pages"][9]["transcription"]  # the Warehousing schedule page is laid out in two columns
    assert t.index("9.6 Bay 6") < t.index("9.7 Chamber 1")  # left column finished before right starts


def test_manufacturer_separate_from_seller(client, h, ids):
    s = ex(client, h, ids, "orion_metals_steel_invoice.pdf")["structured"]
    roles = {(p["role"], p["name"]) for p in s["parties"]}
    assert ("seller", "Orion Metals Distribution Pvt Ltd") in roles
    assert ("manufacturer", "Arcadia Steel Works Limited") in roles


def test_unfamiliar_layout_not_fitted_to_demo():
    """Different labels/columns: unlabeled issuer, 'Buyer (Bill to)', Particulars/HSN/SAC/Per, 'Dated', no currency label."""
    from pathlib import Path

    from app.extract import extract_document
    from app.fields import build
    f = Path(__file__).resolve().parent.parent / "fixtures/extra/sahyadri_unfamiliar_layout.pdf"
    d = build(extract_document(str(f), "application/pdf"))
    inv = d["invoice"]
    assert d["doc_type"] == "invoice"
    assert inv["vendor"]["value"] == "Sahyadri Hardware & Paints" and inv["bill_to"]["value"] == "Meridian Venue Works LLP"
    assert inv["invoice_number"]["value"] == "88/2026-27" and inv["date"]["value"] == "2026-12-05"
    assert [li["amount"] for li in inv["line_items"]] == [29100.0, 11200.0, 6000.0]
    assert inv["line_items"][2]["quantity"] is None
    assert inv["subtotal"]["value"] == 46300.0 and inv["total"]["value"] == 54634.0
    types = [w["type"] for w in d["warnings"]]
    assert "currency_inferred" in types and "total_mismatch" not in types
    assert next(p for p in d["parties"] if p["role"] == "seller")["method"].startswith("heuristic")  # disclosed as heuristic
