"""Demo tenants: two independent firms, three client workspaces, users with different roles.
Runs once on an empty database when DEMO_PASSWORD is set. Fixtures go through the normal upload path."""
import os

from . import config, core, db

FIRMS = {
    "Banyan Ledger LLP": {
        "owner": ("priya@banyanledger.test", "Priya Menon"),
        "clients": {"Juniper Transit": "juniper_transit", "Meridian Venue Works": "meridian_venue_works"},
        "members": [("asha@banyanledger.test", "Asha Rao", "accountant", ["Juniper Transit"]),
                    ("vikram@banyanledger.test", "Vikram Shah", "accountant", ["Meridian Venue Works"]),
                    ("accounts@junipertransit.test", "Juniper Accounts (client user)", "client", ["Juniper Transit"])],
    },
    "Kestrel Tax Partners": {
        "owner": ("kiran@kestreltax.test", "Kiran Das"),
        "clients": {"Cedar Fulfilment": "cedar_fulfilment"},
        "members": [],
    },
}
FAULTS = {"polar_route_service_notice.pdf": "transient_indexing"}  # shows retry -> ready in the job log


def seed(password, fixtures_dir=config.ROOT / "fixtures", upload=True):
    if db.one("SELECT 1 FROM users LIMIT 1"):
        return False
    for firm_name, spec in FIRMS.items():
        email, name = spec["owner"]
        owner_id = core.create_user(email, password, name)
        firm_id = core.create_firm(firm_name, owner_id)
        owner = {"id": owner_id}
        ids = {}
        for cname, folder in spec["clients"].items():
            ids[cname] = core.create_client(owner, firm_id, cname)
            if upload:
                client = db.one("SELECT * FROM clients WHERE id=?", ids[cname])
                for f in sorted((fixtures_dir / folder).iterdir()):
                    core.ingest(owner, client, f.name, f.read_bytes(), FAULTS.get(f.name))
        for m_email, m_name, role, clients in spec["members"]:
            core.add_member(owner, firm_id, m_email, role, password, m_name, ids[clients[0]])
            for extra in clients[1:]:
                core.assign(owner, ids[extra], db.one("SELECT id FROM users WHERE email=?", m_email)["id"])
    return True


def seed_from_env():
    pw = os.environ.get("DEMO_PASSWORD")
    if pw:
        return seed(pw)
    return False
