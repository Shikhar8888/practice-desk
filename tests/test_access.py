"""Cross-firm isolation and client-level access, enforced on the server for every client-scoped surface."""


def client_urls(cid, did):
    return [("get", f"/api/clients/{cid}/documents", None), ("get", f"/api/documents/{did}", None),
            ("get", f"/api/documents/{did}/extraction", None), ("get", f"/api/documents/{did}/file", None),
            ("get", f"/api/documents/{did}/pages/1/image?hl=1,1,50,50", None), ("get", f"/api/clients/{cid}/export", None),
            ("get", f"/api/clients/{cid}/chat", None), ("post", f"/api/clients/{cid}/chat", {"question": "steel"}),
            ("post", f"/api/clients/{cid}/search", {"question": "steel"}), ("post", f"/api/documents/{did}/retry", None)]


def test_other_firm_member_denied_everywhere(client, ids, h):
    cid, did = ids["clients"]["Juniper Transit"], ids["docs"]["kaveri_steel_invoice_text.pdf"]
    for method, url, body in client_urls(cid, did):
        r = getattr(client, method)(url, headers=h["kiran"], **({"json": body} if body else {}))
        assert r.status_code == 404, (url, r.status_code)


def test_unassigned_member_of_same_firm_denied(client, ids, h):
    cid, did = ids["clients"]["Juniper Transit"], ids["docs"]["kaveri_steel_invoice_text.pdf"]
    for method, url, body in client_urls(cid, did):
        r = getattr(client, method)(url, headers=h["vikram"], **({"json": body} if body else {}))
        assert r.status_code == 404, (url, r.status_code)
    me = client.get("/api/me", headers=h["vikram"]).json()
    assert [c["name"] for f in me["firms"] for c in f["clients"]] == ["Meridian Venue Works"]


def test_assigned_accountant_and_owner_allowed(client, ids, h):
    cid = ids["clients"]["Juniper Transit"]
    for who in ("asha", "owner", "clientuser"):
        assert client.get(f"/api/clients/{cid}/documents", headers=h[who]).status_code == 200


def test_client_user_confined_to_own_workspace(client, ids, h):
    assert client.get(f"/api/clients/{ids['clients']['Meridian Venue Works']}/documents", headers=h["clientuser"]).status_code == 404
    # cannot manage the firm
    firm = client.get("/api/me", headers=h["clientuser"]).json()["firms"][0]["id"]
    assert client.post(f"/api/firms/{firm}/clients", json={"name": "x"}, headers=h["clientuser"]).status_code == 404


def test_document_filter_cannot_reach_other_client(client, ids, h):
    """A doc id from another client inside document_ids must be refused, not silently searched."""
    r = client.post(f"/api/clients/{ids['clients']['Juniper Transit']}/chat", headers=h["owner"],
                    json={"question": "steel", "document_ids": [ids["docs"]["orion_metals_steel_invoice.pdf"]]})
    assert r.status_code == 404


def test_signup_creates_isolated_firm(client, ids):
    r = client.post("/api/auth/signup", json={"email": "solo@new.test", "password": "pass-1234", "firm_name": "Solo CA"})
    assert r.status_code == 201
    hh = {"Authorization": "Bearer " + r.json()["token"]}
    me = client.get("/api/me", headers=hh).json()
    assert [(f["name"], f["role"]) for f in me["firms"]] == [("Solo CA", "owner")]
    assert client.get(f"/api/clients/{ids['clients']['Juniper Transit']}/documents", headers=hh).status_code == 404
    # signing up with an existing member's email does not hijack that account or firm
    r2 = client.post("/api/auth/signup", json={"email": "asha@banyanledger.test", "password": "x-12345678", "firm_name": "Evil"})
    assert r2.status_code == 422


def test_assignment_grants_and_revokes(client, ids, h):
    cid = ids["clients"]["Juniper Transit"]
    vik = client.get("/api/me", headers=h["vikram"]).json()["user"]["id"]
    assert client.post(f"/api/clients/{cid}/assignments", json={"user_id": vik}, headers=h["owner"]).status_code == 201
    assert client.get(f"/api/clients/{cid}/documents", headers=h["vikram"]).status_code == 200
    assert client.delete(f"/api/clients/{cid}/assignments/{vik}", headers=h["owner"]).status_code == 200
    assert client.get(f"/api/clients/{cid}/documents", headers=h["vikram"]).status_code == 404
    # an accountant cannot assign themselves
    assert client.post(f"/api/clients/{cid}/assignments", json={"user_id": vik}, headers=h["vikram"]).status_code == 404


def test_unauthenticated_rejected(client, ids):
    assert client.get(f"/api/clients/{ids['clients']['Juniper Transit']}/documents").status_code == 401
