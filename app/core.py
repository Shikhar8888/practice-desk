"""Accounts, tenancy, access checks and ingest. All tenant checks live here and are used by every route."""
import hashlib
import hmac
import os
import secrets
import time
import uuid
from pathlib import Path

from . import config, db


class Denied(Exception):
    """Not found or no access. Same answer either way, so other firms' ids can't be probed."""


class Invalid(Exception):
    pass


def new_id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# ----------------------------------------------------------------------------- auth
def hash_pw(pw):
    salt = os.urandom(16)
    return salt.hex() + ":" + hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()


def check_pw(pw, stored):
    salt, h = stored.split(":")
    return hmac.compare_digest(hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1).hex(), h)


def create_user(email, password, name=None):
    email = email.strip().lower()
    if "@" not in email or len(password) < 8:
        raise Invalid("A valid email and a password of at least 8 characters are required")
    if db.one("SELECT 1 FROM users WHERE email=?", email):
        raise Invalid("Email already registered")
    uid = new_id("usr")
    with db.tx() as c:
        c.execute("INSERT INTO users(id,email,name,pw_hash,created_at) VALUES(?,?,?,?,?)",
                  (uid, email, name or email.split("@")[0], hash_pw(password), time.time()))
    return uid


def signup(email, password, name, firm_name):
    """Self-serve signup always creates a NEW firm owned by the new user; it can never join an existing firm."""
    if not firm_name or not firm_name.strip():
        raise Invalid("Practice name is required")
    uid = create_user(email, password, name)
    fid = create_firm(firm_name.strip(), uid)
    return uid, fid


def create_firm(name, owner_id):
    fid = new_id("firm")
    with db.tx() as c:
        c.execute("INSERT INTO firms(id,name,created_at) VALUES(?,?,?)", (fid, name, time.time()))
        c.execute("INSERT INTO memberships(user_id,firm_id,role) VALUES(?,?,?)", (owner_id, fid, "owner"))
    return fid


def login(email, password):
    u = db.one("SELECT * FROM users WHERE email=?", email.strip().lower())
    if not u or not check_pw(password, u["pw_hash"]):
        raise Denied("Invalid email or password")
    token = secrets.token_urlsafe(32)
    with db.tx() as c:
        c.execute("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), u["id"], time.time() + config.SESSION_TTL_SECONDS))
    return token, u


def user_for_token(token):
    if not token:
        return None
    s = db.one("SELECT u.id, u.email, u.name FROM sessions s JOIN users u ON u.id=s.user_id "
               "WHERE s.token_hash=? AND s.expires_at>?", hashlib.sha256(token.encode()).hexdigest(), time.time())
    return s


def logout(token):
    with db.tx() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))


# ----------------------------------------------------------------------------- tenancy
def role_in(user_id, firm_id):
    m = db.one("SELECT role FROM memberships WHERE user_id=? AND firm_id=?", user_id, firm_id)
    return m["role"] if m else None


def require_firm_admin(user, firm_id):
    if role_in(user["id"], firm_id) not in ("owner", "admin"):
        raise Denied()


def client_for(user, client_id):
    """THE access check for client data: member of the client's firm AND (owner/admin OR assigned to the client)."""
    c = db.one("SELECT * FROM clients WHERE id=?", client_id)
    if not c:
        raise Denied()
    role = role_in(user["id"], c["firm_id"])
    if role in ("owner", "admin"):
        return c
    if role in ("accountant", "client") and db.one("SELECT 1 FROM assignments WHERE client_id=? AND user_id=?",
                                                    client_id, user["id"]):
        return c
    raise Denied()


def doc_for(user, doc_id):
    d = db.one("SELECT * FROM documents WHERE id=?", doc_id)
    if not d:
        raise Denied()
    c = client_for(user, d["client_id"])
    if d["firm_id"] != c["firm_id"]:  # defence in depth
        raise Denied()
    return d


def accessible_clients(user, firm_id):
    role = role_in(user["id"], firm_id)
    if role in ("owner", "admin"):
        return db.all_("SELECT id, name FROM clients WHERE firm_id=? ORDER BY name", firm_id)
    if role:
        return db.all_("SELECT c.id, c.name FROM clients c JOIN assignments a ON a.client_id=c.id "
                       "WHERE c.firm_id=? AND a.user_id=? ORDER BY c.name", firm_id, user["id"])
    return []


def me(user):
    firms = db.all_("SELECT f.id, f.name, m.role FROM memberships m JOIN firms f ON f.id=m.firm_id WHERE m.user_id=? "
                    "ORDER BY f.name", user["id"])
    for f in firms:
        f["clients"] = accessible_clients(user, f["id"])
    return {"user": user, "firms": firms}


def create_client(user, firm_id, name):
    require_firm_admin(user, firm_id)
    if not name or not name.strip():
        raise Invalid("Client name is required")
    cid = new_id("cli")
    with db.tx() as c:
        c.execute("INSERT INTO clients(id,firm_id,name,created_at) VALUES(?,?,?,?)", (cid, firm_id, name.strip(), time.time()))
    return cid


def add_member(user, firm_id, email, role, password=None, name=None, client_id=None):
    """Invite: owner/admin adds a person to THIS firm (creating the account if needed)."""
    require_firm_admin(user, firm_id)
    if role not in ("admin", "accountant", "client"):
        raise Invalid("Role must be admin, accountant or client")
    if role == "client" and not client_id:
        raise Invalid("A client user must be attached to one client workspace")
    existing = db.one("SELECT id FROM users WHERE email=?", email.strip().lower())
    if existing:
        uid = existing["id"]
    else:
        if not password:
            raise Invalid("A temporary password is required for a new account")
        uid = create_user(email, password, name)
    if role_in(uid, firm_id):
        raise Invalid("Already a member of this firm")
    with db.tx() as c:
        c.execute("INSERT INTO memberships(user_id,firm_id,role) VALUES(?,?,?)", (uid, firm_id, role))
    if client_id:
        assign(user, client_id, uid)
    return uid


def assign(user, client_id, user_id):
    c = db.one("SELECT * FROM clients WHERE id=?", client_id)
    if not c:
        raise Denied()
    require_firm_admin(user, c["firm_id"])
    role = role_in(user_id, c["firm_id"])
    if not role:
        raise Invalid("User is not a member of this firm")
    if role == "client" and db.one("SELECT 1 FROM assignments a JOIN clients c ON c.id=a.client_id "
                                   "WHERE a.user_id=? AND c.firm_id=? AND a.client_id<>?", user_id, c["firm_id"], client_id):
        raise Invalid("A client user can only access their own client workspace")
    with db.tx() as t:
        t.execute("INSERT OR IGNORE INTO assignments(client_id,user_id) VALUES(?,?)", (client_id, user_id))


def unassign(user, client_id, user_id):
    c = db.one("SELECT * FROM clients WHERE id=?", client_id)
    if not c:
        raise Denied()
    require_firm_admin(user, c["firm_id"])
    with db.tx() as t:
        t.execute("DELETE FROM assignments WHERE client_id=? AND user_id=?", (client_id, user_id))


def members(user, firm_id):
    require_firm_admin(user, firm_id)
    rows = db.all_("SELECT u.id, u.email, u.name, m.role FROM memberships m JOIN users u ON u.id=m.user_id "
                   "WHERE m.firm_id=? ORDER BY m.role, u.email", firm_id)
    for r in rows:
        r["clients"] = [x["client_id"] for x in db.all_(
            "SELECT a.client_id FROM assignments a JOIN clients c ON c.id=a.client_id WHERE a.user_id=? AND c.firm_id=?",
            r["id"], firm_id)]
    return rows


# ----------------------------------------------------------------------------- ingest
MAGIC = [(b"%PDF-", "application/pdf", ".pdf"), (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
         (b"\xff\xd8\xff", "image/jpeg", ".jpg")]
FAULTS = {"transient_extraction", "transient_indexing", "permanent_indexing"}


def sniff(data, filename):
    for magic, mime, ext in MAGIC:
        if data.startswith(magic):
            return mime, ext
    raise Invalid(f"Unsupported file type for '{filename}': only PDF, PNG and JPEG are accepted")


def ingest(user, client, filename, data, fault=None):
    """Validate, store and enqueue. Returns immediately with a stable document id (no OCR on this path).
    Same bytes in the same workspace -> the existing document (no duplicate searchable records)."""
    if len(data) == 0:
        raise Invalid(f"'{filename}' is empty")
    if len(data) > config.MAX_FILE_MB * 1024 * 1024:
        raise Invalid(f"'{filename}' is larger than {config.MAX_FILE_MB} MB")
    mime, ext = sniff(data, filename)
    if fault and (fault not in FAULTS or not config.ALLOW_FAULT_INJECTION):
        raise Invalid("Unknown fault injection option")
    sha = hashlib.sha256(data).hexdigest()
    dup = db.one("SELECT id, status, filename FROM documents WHERE client_id=? AND sha256=?", client["id"], sha)
    if dup:
        return dict(dup, duplicate=True)
    n = db.one("SELECT COUNT(*) n FROM documents WHERE client_id=?", client["id"])["n"]
    if n >= config.MAX_DOCS_PER_CLIENT:
        raise Invalid(f"Workspace limit of {config.MAX_DOCS_PER_CLIENT} documents reached")
    doc_id = new_id("doc")
    path = config.FILES_DIR / client["firm_id"] / client["id"] / f"{doc_id}{ext}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    now = time.time()
    try:
        with db.tx() as c:
            c.execute("INSERT INTO documents(id,firm_id,client_id,filename,mime,size,sha256,storage_path,uploaded_by,status,"
                      "stage,max_attempts,next_run_at,fault,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (doc_id, client["firm_id"], client["id"], Path(filename).name[:200], mime, len(data), sha, str(path),
                       user["id"] if user else None, "queued", "extraction", config.MAX_ATTEMPTS, now, fault, now, now))
            c.execute("INSERT INTO job_events(doc_id,at,event,detail) VALUES(?,?,?,?)", (doc_id, now, "queued", "uploaded"))
    except Exception as e:  # unique (client, sha256) race with a concurrent identical upload
        path.unlink(missing_ok=True)
        dup = db.one("SELECT id, status, filename FROM documents WHERE client_id=? AND sha256=?", client["id"], sha)
        if dup:
            return dict(dup, duplicate=True)
        raise e
    return {"id": doc_id, "status": "queued", "filename": filename, "duplicate": False}
