// Practice Desk UI: plain JS, bearer token in sessionStorage (one session per tab).
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const S = { token: sessionStorage.getItem("pd_token"), me: null, firm: null, client: null, docs: [], page: 1, extraction: null, poll: null };

async function api(path, opts = {}) {
  const headers = opts.headers || {};
  if (S.token) headers.Authorization = "Bearer " + S.token;
  if (opts.json) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); }
  const r = await fetch(path, { ...opts, headers });
  if (r.status === 401 && S.token) { logout(); throw new Error("Session expired"); }
  if (!r.ok) { let d; try { d = (await r.json()).detail; } catch { d = r.statusText; } throw new Error(typeof d === "string" ? d : JSON.stringify(d)); }
  const ct = r.headers.get("content-type") || "";
  return ct.includes("json") ? r.json() : r.blob();
}
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTime = (t) => (t ? new Date(t * 1000).toLocaleTimeString() : "");

// ------------------------------------------------------------------ auth
$("#loginForm").onsubmit = async (e) => {
  e.preventDefault(); const f = new FormData(e.target);
  try { const r = await api("/api/auth/login", { method: "POST", json: Object.fromEntries(f) }); setToken(r.token); }
  catch (err) { $("#loginErr").textContent = err.message; }
};
$("#signupForm").onsubmit = async (e) => {
  e.preventDefault(); const f = new FormData(e.target);
  try { const r = await api("/api/auth/signup", { method: "POST", json: Object.fromEntries(f) }); setToken(r.token); }
  catch (err) { $("#signupErr").textContent = err.message; }
};
$("#logoutBtn").onclick = async () => { try { await api("/api/auth/logout", { method: "POST" }); } catch {} logout(); };
function setToken(t) { S.token = t; sessionStorage.setItem("pd_token", t); boot(); }
function logout() { S.token = null; sessionStorage.removeItem("pd_token"); location.hash = ""; boot(); }

// ------------------------------------------------------------------ context (firm + client)
async function boot() {
  clearInterval(S.poll);
  if (!S.token) { show("#auth"); hide("#app"); hide("#context"); hide("#who"); return; }
  try { S.me = await api("/api/me"); } catch { return; }
  hide("#auth"); show("#app"); show("#context"); show("#who");
  $("#whoName").textContent = S.me.user.email;
  $("#firmSel").innerHTML = S.me.firms.map((f) => `<option value="${f.id}">${esc(f.name)} (${f.role})</option>`).join("");
  const route = parseHash();
  let firm = S.me.firms.find((f) => f.clients.some((c) => c.id === route.client)) || S.me.firms.find((f) => f.id === sessionStorage.getItem("pd_firm")) || S.me.firms[0];
  if (route.client && !S.me.firms.some((f) => f.clients.some((c) => c.id === route.client))) {
    // A link to a client this user cannot see: the server will refuse it too; show that plainly.
    alert("Access denied: you are not assigned to that client workspace (or it does not exist).");
    route.client = null; history.replaceState(null, "", "#");
  }
  selectFirm(firm?.id, route.client);
  if (route.doc) openCitation(route.doc, route.page, route.hl);
}
$("#firmSel").onchange = () => selectFirm($("#firmSel").value);
$("#clientSel").onchange = () => selectClient($("#clientSel").value);

function selectFirm(firmId, clientId) {
  S.firm = S.me.firms.find((f) => f.id === firmId) || null;
  if (!S.firm) { $("#ctxBadge").textContent = "No firm"; return; }
  sessionStorage.setItem("pd_firm", S.firm.id);
  $("#firmSel").value = S.firm.id;
  $$(".adminOnly").forEach((el) => el.classList.toggle("hidden", !["owner", "admin"].includes(S.firm.role)));
  $("#clientSel").innerHTML = S.firm.clients.map((c) => `<option value="${c.id}">${esc(c.name)}</option>`).join("");
  const c = S.firm.clients.find((x) => x.id === clientId) || S.firm.clients[0];
  selectClient(c?.id);
}

function selectClient(clientId) {
  S.client = S.firm.clients.find((c) => c.id === clientId) || null;
  $("#noClient").classList.toggle("hidden", !!S.client);
  $("#ctxBadge").textContent = S.client ? `${S.firm.name} › ${S.client.name}` : `${S.firm.name} › (no client)`;
  // switching client drops all client-specific state: no chat context leaks between workspaces
  S.docs = []; S.extraction = null; $("#chatLog").innerHTML = ""; $("#docTable tbody").innerHTML = "";
  $("#pageImg").removeAttribute("src"); $("#overlays").innerHTML = ""; $("#sub-trans").textContent = "";
  if (S.client) { sessionStorage.setItem("pd_client", S.client.id); history.replaceState(null, "", `#/c/${S.client.id}`); }
  if (S.client) { loadDocs(); loadChat(); }
  const tab = $(".tabs button.active").dataset.tab; showTab(tab);
}

function parseHash() {
  const m = location.hash.match(/^#\/c\/([^/?]+)(?:\/doc\/([^/?]+)\/p\/(\d+))?(?:\?hl=([\d.,-]+))?/);
  return m ? { client: m[1], doc: m[2], page: +m[3] || 1, hl: m[4] } : {};
}

// ------------------------------------------------------------------ tabs
$$(".tabs button").forEach((b) => (b.onclick = () => showTab(b.dataset.tab)));
function showTab(tab) {
  $$(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $$(".tab").forEach((t) => t.classList.toggle("hidden", t.id !== "tab-" + tab || (!S.client && !["team", "ops"].includes(tab))));
  if (tab === "team") loadTeam();
  if (tab === "ops") loadOps();
  if (tab === "inspect") fillInspectSelect();
}
function show(s) { $(s).classList.remove("hidden"); } function hide(s) { $(s).classList.add("hidden"); }

// ------------------------------------------------------------------ documents
$("#uploadForm").onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData(); for (const f of $("#files").files) fd.append("files", f);
  fd.append("simulate", e.target.simulate.value);
  $("#uploadMsg").textContent = "Uploading…";
  try {
    const r = await api(`/api/clients/${S.client.id}/documents`, { method: "POST", body: fd });
    $("#uploadMsg").innerHTML = r.accepted.map((a) => a.duplicate ? `↺ ${esc(a.filename)}: identical file already in this workspace (${a.id}); no new record` : `✓ ${esc(a.filename)} queued as ${a.id}`).join("<br>") +
      r.rejected.map((x) => `<br><span class="err">✗ ${esc(x.filename)}: ${esc(x.reason)}</span>`).join("");
    $("#files").value = ""; loadDocs();
  } catch (err) { $("#uploadMsg").innerHTML = `<span class="err">${esc(err.message)}</span>`; }
};

async function loadDocs() {
  if (!S.client) return;
  const cid = S.client.id;
  const docs = await api(`/api/clients/${cid}/documents`);
  if (!S.client || S.client.id !== cid) return;
  S.docs = docs;
  $("#docTable tbody").innerHTML = docs.map((d) => `<tr>
    <td><b>${esc(d.filename)}</b><br><span class="muted small">${d.id} · ${(d.size / 1024).toFixed(0)} KB · ${fmtTime(d.created_at)}</span></td>
    <td><span class="st st-${d.status}">${esc(d.status_label)}</span></td>
    <td>${d.page_count ?? ""}</td><td>${d.attempts}/${d.max_attempts}</td>
    <td class="small">${esc(d.last_error || "")}</td>
    <td>${d.status === "ready" ? `<button class="ghost" onclick="inspect('${d.id}')">Inspect</button>` : ""}
        ${d.status === "failed" ? `<button onclick="retryDoc('${d.id}')">Retry</button>` : ""}
        <button class="ghost" onclick="showEvents('${d.id}')">Log</button></td></tr>`).join("") || `<tr><td colspan="6" class="muted">No documents yet.</td></tr>`;
  const busy = docs.some((d) => ["queued", "processing"].includes(d.status));
  clearInterval(S.poll); if (busy) S.poll = setInterval(loadDocs, 2000);
  fillScope(); updateIndexNote();
}
async function retryDoc(id) { await api(`/api/documents/${id}/retry`, { method: "POST" }); loadDocs(); }
async function showEvents(id) {
  const d = await api(`/api/documents/${id}`);
  const box = $("#events"); show("#events");
  box.innerHTML = `<b>Job log: ${esc(d.filename)}</b> (${d.id})<table class="grid small">${d.events.map((e) => `<tr><td>${fmtTime(e.at)}</td><td>${esc(e.event)}</td><td>${esc(e.detail)}</td></tr>`).join("")}</table>`;
}

// ------------------------------------------------------------------ inspect extraction
function fillInspectSelect() {
  const ready = S.docs.filter((d) => d.status === "ready");
  const cur = $("#inspectDoc").value;
  $("#inspectDoc").innerHTML = ready.map((d) => `<option value="${d.id}">${esc(d.filename)}</option>`).join("");
  if (ready.length && !S.extraction) inspect(cur && ready.some((d) => d.id === cur) ? cur : ready[0].id, true);
}
$("#inspectDoc").onchange = () => inspect($("#inspectDoc").value, true);
async function inspect(id, stay) {
  if (!stay) showTab("inspect");
  $("#inspectDoc").value = id;
  S.extraction = await api(`/api/documents/${id}/extraction`); S.page = 1;
  $("#dlJson").onclick = (e) => { e.preventDefault(); download(`${id}.json`, S.extraction); };
  $("#dlClient").onclick = async (e) => { e.preventDefault(); download(`${S.client.id}-export.json`, await api(`/api/clients/${S.client.id}/export`)); };
  renderStructured(); renderWarnings(); renderPage();
}
function download(name, obj) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(obj, null, 2)], { type: "application/json" })); a.download = name; a.click();
}
$("#prevPage").onclick = () => { if (S.extraction && S.page > 1) { S.page--; renderPage(); } };
$("#nextPage").onclick = () => { if (S.extraction && S.page < S.extraction.pages.length) { S.page++; renderPage(); } };
async function pageImage(docId, page, hl, crop) {
  const q = new URLSearchParams(); if (hl) q.set("hl", hl.join(",")); if (crop) q.set("crop", "1");
  return URL.createObjectURL(await api(`/api/documents/${docId}/pages/${page}/image?${q}`));
}
async function renderPage(hl) {
  const ex = S.extraction, p = ex.pages[S.page - 1];
  $("#pageInfo").textContent = ` page ${S.page} / ${ex.pages.length} · ${p.method} `;
  $("#sub-trans").textContent = p.transcription;
  const img = $("#pageImg"); img.src = await pageImage(ex.document.id, S.page, hl);
  img.onload = () => {
    const k = img.clientWidth / p.width; const ov = $("#overlays"); ov.innerHTML = "";
    const add = (bb, cls, title) => { const d = document.createElement("div"); d.className = cls; d.title = title;
      Object.assign(d.style, { left: bb[0] * k + "px", top: bb[1] * k + "px", width: (bb[2] - bb[0]) * k + "px", height: (bb[3] - bb[1]) * k + "px" }); ov.appendChild(d); };
    for (const b of p.blocks) if (b.type === "table") for (const r of b.rows) add(r.bbox, r.flagged ? "flag" : "", Object.values(r.cells).join(" | "));
    for (const f of p.flags) add(f.bbox, "flag", `${f.reason}${f.ocr_candidate ? ": OCR saw '" + f.ocr_candidate + "'" : ""}`);
    if (hl) add(hl, "sel", "cited evidence");
  };
}
function anchorLink(a) { return a ? `<span class="anchor" onclick='gotoAnchor(${JSON.stringify(a)})'>p.${a.page} ⌖</span>` : `<span class="muted small">no anchor</span>`; }
function gotoAnchor(a) { S.page = a.page; renderPage(a.bbox); }
const val = (v) => (v === null || v === undefined ? `<span class="muted">missing</span>` : esc(typeof v === "number" ? v.toLocaleString("en-IN", { minimumFractionDigits: 2 }) : v));
function renderStructured() {
  const s = S.extraction.structured; let h = `<p><b>Type:</b> ${esc(s.doc_type)}</p>`;
  if (s.invoice) {
    const i = s.invoice;
    h += `<table class="grid kv">` + ["vendor", "vendor_gstin", "bill_to", "invoice_number", "currency", "subtotal", "total"].map((k) => `<tr><td>${k}</td><td>${val(i[k].value)}</td><td>${anchorLink(i[k].anchor)}</td></tr>`).join("") +
      `<tr><td>date</td><td>${val(i.date.value)} <span class="muted small">(${esc(i.date.raw || "")})</span></td><td>${anchorLink(i.date.anchor)}</td></tr>` +
      `<tr><td>rows sum</td><td>${val(i.rows_sum)}</td><td></td></tr></table><h4>Line items</h4><table class="grid small"><tr><th>Description</th><th>Qty</th><th>Unit price</th><th>Amount</th><th></th></tr>` +
      i.line_items.map((li) => `<tr${li.flagged ? ' style="background:#fde2e1"' : ""}><td>${esc(li.description)}</td><td>${val(li.quantity)}</td><td>${val(li.unit_price)}</td><td>${val(li.amount)}</td><td>${anchorLink(li.anchor)}</td></tr>`).join("") + `</table>`;
  }
  const parties = s.parties.filter((p) => p.role !== "register_entry");
  h += `<h4>Parties</h4><table class="grid small">` + parties.map((p) => `<tr><td>${esc(p.role)}</td><td>${esc(p.name)}</td><td>${esc(p.gstin || "")}</td><td>${anchorLink(p.name_anchor)}</td></tr>`).join("") + `</table>`;
  const reg = s.parties.filter((p) => p.role === "register_entry").length; if (reg) h += `<p class="small muted">${reg} register rows with GSTINs extracted (see JSON).</p>`;
  h += `<h4>Key / values</h4><table class="grid small">` + s.key_values.slice(0, 40).map((k) => `<tr><td>${esc(k.key)}</td><td>${esc(k.value)}</td><td>${anchorLink(k.anchor)}</td></tr>`).join("") + `</table>`;
  $("#sub-struct").innerHTML = h;
}
function renderWarnings() {
  const s = S.extraction.structured;
  $("#sub-warn").innerHTML = (s.warnings.length ? `<ul>${s.warnings.map((w) => `<li><b>${esc(w.type)}</b>: ${esc(w.detail || "")} ${w.page ? anchorLink({ page: w.page, bbox: w.bbox }) : ""}</li>`).join("")}</ul>` : "<p>No warnings.</p>") +
    `<h4>Flagged regions (not used as data)</h4>` + (s.flags.length ? `<ul>${s.flags.map((f) => `<li>${esc(f.reason)} ${f.confidence !== null ? `(conf ${f.confidence})` : ""}: ${f.ocr_candidate ? `OCR candidate “${esc(f.ocr_candidate)}”` : "no text recognised"} ${anchorLink(f)}</li>`).join("")}</ul>` : "<p>None.</p>");
}
$$(".subtabs button").forEach((b) => (b.onclick = () => { $$(".subtabs button").forEach((x) => x.classList.toggle("active", x === b)); $$(".sub").forEach((x) => x.classList.toggle("hidden", x.id !== "sub-" + b.dataset.sub)); }));

// ------------------------------------------------------------------ ask
const EXAMPLES = ["Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer?",
  "Who supplied our steel stock, timber and safety shoes? What GSTIN is listed for the timber supplier?",
  "What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it?",
  "What is the penalty for late payment of invoices under the agreement?"];
$("#examples").innerHTML = "Examples: " + EXAMPLES.map((q) => `<button type="button">${esc(q)}</button>`).join("");
$$("#examples button").forEach((b) => (b.onclick = () => { $("#question").value = b.textContent; }));
function fillScope() {
  const cur = $("#scope").value;
  $("#scope").innerHTML = `<option value="">All ready documents</option>` + S.docs.filter((d) => d.status === "ready").map((d) => `<option value="${d.id}">Only: ${esc(d.filename)}</option>`).join("");
  $("#scope").value = cur && S.docs.some((d) => d.id === cur) ? cur : "";
}
function updateIndexNote() {
  const pending = S.docs.filter((d) => ["queued", "processing"].includes(d.status)).length;
  const ready = S.docs.filter((d) => d.status === "ready").length;
  $("#indexNote").textContent = `Answers use ${ready} ready document(s) in ${S.client?.name || ""}.` + (pending ? ` ${pending} still processing: not included until Ready.` : "");
}
async function loadChat() {
  const cid = S.client.id; const hist = await api(`/api/clients/${cid}/chat`);
  if (S.client?.id !== cid) return;
  $("#chatLog").innerHTML = "";
  for (const m of hist) m.role === "user" ? addUser(m.content) : addAnswer(m.payload);
}
$("#askForm").onsubmit = async (e) => {
  e.preventDefault(); const q = $("#question").value.trim(); if (!q) return;
  const cid = S.client.id; addUser(q); $("#question").value = "";
  try {
    const body = { question: q, document_ids: $("#scope").value ? [$("#scope").value] : null };
    const r = await api(`/api/clients/${cid}/chat`, { method: "POST", json: body });
    if (S.client?.id === cid) addAnswer(r);
  } catch (err) { addAnswer({ answer: "Error: " + err.message, citations: [], status: "error" }); }
};
function addUser(q) { const d = document.createElement("div"); d.className = "msg user"; d.textContent = q; $("#chatLog").appendChild(d); }
function md(s) {
  return esc(s).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/\*(.+?)\*/g, "<i>$1</i>")
    .replace(/\[(\d+)\]/g, `<a class="cite" data-n="$1">$1</a>`).replace(/^- /gm, "• ").replace(/\n/g, "<br>");
}
function addAnswer(r) {
  if (!r) return;
  const d = document.createElement("div");
  d.className = "msg" + (r.status === "not_found" ? " notfound" : "") + (r.conflict ? " conflict" : "");
  d.innerHTML = md(r.answer) + `<div class="meta">${r.status || ""} · ${r.mode || ""}${r.cache ? ` · cache <b>${r.cache.status}</b> (key ${r.cache.key.slice(0, 8)}, index v${r.cache.index_version})` : ""}${r.took_ms !== undefined ? ` · ${r.took_ms} ms` : ""}${r.index?.pending ? ` · ${r.index.pending} doc(s) still processing, not searched` : ""}</div>`;
  d.querySelectorAll(".cite").forEach((a) => (a.onclick = () => showEvidence(r.citations.find((c) => c.n === +a.dataset.n))));
  $("#chatLog").appendChild(d); $("#chatLog").scrollTop = 1e9;
}
async function showEvidence(c) {
  if (!c) return;
  const link = `#/c/${S.client.id}/doc/${c.doc_id}/p/${c.page}${c.bbox ? "?hl=" + c.bbox.map((v) => v.toFixed(1)).join(",") : ""}`;
  $("#modalBody").innerHTML = `<div class="evidence"><h3>[${c.n}] ${esc(c.filename)}, page ${c.page}</h3>
    <p class="small muted">${esc(c.role || c.kind)}${c.section ? ` · section: ${esc(c.section)}` : ""} · link: <a href="${link}">${esc(link)}</a></p>
    ${c.context_before ? `<div class="ctx">…${esc(c.context_before)}</div>` : ""}<div class="passage">${esc(c.text)}</div>${c.context_after ? `<div class="ctx">${esc(c.context_after)}…</div>` : ""}
    <p><button id="openInspect">Open in inspector</button> <a class="button" id="openOrig" href="#">Open original file</a></p>
    <p class="small muted">Highlighted region on the source page:</p><img id="evImg"></div>`;
  show("#modal");
  $("#evImg").src = await pageImage(c.doc_id, c.page, c.bbox);
  $("#openInspect").onclick = () => { hide("#modal"); openCitation(c.doc_id, c.page, c.bbox?.join(",")); };
  $("#openOrig").onclick = async (e) => { e.preventDefault(); window.open(URL.createObjectURL(await api(`/api/documents/${c.doc_id}/file`))); };
}
async function openCitation(docId, page, hl) {
  try {
    await inspect(docId); S.page = page || 1;
    $("#inspectDoc").value = docId; renderPage(hl ? hl.split(",").map(Number) : null);
  } catch (err) { alert("Access denied or not found: " + err.message); }
}
$("#modalClose").onclick = () => hide("#modal");
window.addEventListener("hashchange", () => { const r = parseHash(); if (r.doc && S.me) openCitation(r.doc, r.page, r.hl); });

// ------------------------------------------------------------------ team & ops
async function loadTeam() {
  if (!S.firm || !["owner", "admin"].includes(S.firm.role)) return;
  const members = await api(`/api/firms/${S.firm.id}/members`);
  const clients = S.firm.clients;
  $("#memberClient").innerHTML = `<option value="">(assign to client…)</option>` + clients.map((c) => `<option value="${c.id}">${esc(c.name)}</option>`).join("");
  $("#memberTable").innerHTML = `<tr><th>Person</th><th>Role</th>${clients.map((c) => `<th>${esc(c.name)}</th>`).join("")}</tr>` +
    members.map((m) => `<tr><td>${esc(m.name)}<br><span class="small muted">${esc(m.email)}</span></td><td>${m.role}</td>${clients.map((c) => ["owner", "admin"].includes(m.role) ? `<td class="muted small">all</td>` :
      `<td><input type="checkbox" ${m.clients.includes(c.id) ? "checked" : ""} onchange="toggleAssign('${c.id}','${m.id}',this.checked)"></td>`).join("")}</tr>`).join("");
}
async function toggleAssign(cid, uid, on) {
  try { on ? await api(`/api/clients/${cid}/assignments`, { method: "POST", json: { user_id: uid } }) : await api(`/api/clients/${cid}/assignments/${uid}`, { method: "DELETE" }); }
  catch (err) { alert(err.message); } loadTeam();
}
$("#clientForm").onsubmit = async (e) => {
  e.preventDefault(); await api(`/api/firms/${S.firm.id}/clients`, { method: "POST", json: { name: e.target.name.value } });
  e.target.reset(); const keep = S.firm.id; S.me = await api("/api/me"); selectFirm(keep); showTab("team");
};
$("#memberForm").onsubmit = async (e) => {
  e.preventDefault(); const body = Object.fromEntries(new FormData(e.target)); if (!body.client_id) delete body.client_id;
  try { await api(`/api/firms/${S.firm.id}/members`, { method: "POST", json: body }); e.target.reset(); $("#memberErr").textContent = ""; loadTeam(); }
  catch (err) { $("#memberErr").textContent = err.message; }
};
async function loadOps() { $("#metrics").textContent = JSON.stringify(await api("/api/metrics"), null, 2); }

boot();
