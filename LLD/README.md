# Practice Desk: Low-Level Design

This document covers the module map, the data model, API contracts, access checks, job states, retry and dedup rules, extraction and citation mapping, retrieval and answering, the reuse cache, and the upload-to-search sequence. The architecture and scale design are in [`../HLD/README.md`](../HLD/README.md).

## 1. Module map

| Module | Responsibility |
|---|---|
| `app/main.py` | HTTP routes, bearer auth dependency, metrics, static UI |
| `app/core.py` | Accounts, signup, firms, members, assignments, **access checks** (`client_for`, `doc_for`), ingest + dedup |
| `app/worker.py` | Durable job queue on `documents`: claim/lease, stages, retries, lease recovery, fault injection |
| `app/extract.py` | PDF/image → segments (text layer or OCR) → rows → tables → reading order → transcription, flags. Page render with highlight |
| `app/fields.py` | Document type, key/values, parties (seller, bill-to, manufacturer, GST registrant, register rows), invoice fields and checks |
| `app/search.py` | Chunking, FTS5 index writes, query → BM25 candidates → coverage re-rank, answer cache |
| `app/qa.py` | Question splitting, intents, role answers from facts, clause answers, conflict reporting, "Not found" |
| `app/llm.py` | Optional answer rewrite (Gemini) with citation validation and fallback |
| `app/seed.py` | Demo firms, users and uploads (through the normal ingest path) |

## 2. Data model

```mermaid
erDiagram
    users ||--o{ memberships : has
    firms ||--o{ memberships : has
    firms ||--o{ clients : owns
    clients ||--o{ assignments : grants
    users ||--o{ assignments : receives
    users ||--o{ sessions : holds
    clients ||--o{ documents : contains
    documents ||--o{ job_events : logs
    documents ||--o{ pages : has
    documents ||--o| extractions : has
    documents ||--o{ chunks : indexed_as
    chunks ||--|| chunk_fts : "rowid = chunks.id"
    clients ||--o{ chat_messages : scopes

    users { text id PK; text email UK; text pw_hash "scrypt + salt" }
    firms { text id PK; text name }
    memberships { text user_id PK; text firm_id PK; text role "owner|admin|accountant|client" }
    clients { text id PK; text firm_id FK; text name; int index_version "bumped when a doc becomes Ready" }
    assignments { text client_id PK; text user_id PK }
    sessions { text token_hash PK "sha256(token)"; text user_id; real expires_at }
    documents { text id PK; text firm_id; text client_id FK; text filename; text mime; text sha256 "UNIQUE(client_id, sha256)"; text status "queued|processing|ready|failed"; text stage "extraction|indexing|done"; int attempts; int max_attempts; real next_run_at; real lease_until; text error_stage; text last_error; text fault }
    job_events { int id PK; text doc_id; real at; text event; text detail }
    pages { text doc_id PK; int page_no PK; text method "text|ocr|mixed"; text text; json blocks; json flags }
    extractions { text doc_id PK; text doc_type; json data }
    chunks { int id PK; text doc_id; text client_id; text firm_id; int page_no; json bbox; text kind "text|table_row|totals|fact|annotation"; text section; text text; text ctx_before; text ctx_after }
    chat_messages { int id PK; text client_id; text user_id; text role; text content; json payload }
```

`chunk_fts` is an FTS5 table (`porter unicode61`) over `text`, `section` and `meta` (doc type + filename), with `rowid = chunks.id`.

## 3. API contracts

All endpoints are JSON. Authentication is `Authorization: Bearer <token>` from login or signup. Errors return `{"detail": "..."}`.
**Any client or document outside the caller's access returns `404 Not found or access denied`**, the same response as for an id that doesn't exist.

| Method & path | Who | Request | Response |
|---|---|---|---|
| `POST /api/auth/signup` | anyone | `{email, password(≥8), name?, firm_name}` | `201 {token, user_id, firm_id}`. Always creates a **new** firm owned by the caller. Existing email → 422 |
| `POST /api/auth/login` | anyone | `{email, password}` | `{token, user}`. Bad credentials → 401 |
| `POST /api/auth/logout` | user | none | `{ok}` |
| `GET /api/me` | user | none | `{user, firms:[{id,name,role,clients:[{id,name}]}]}`. Lists only clients the caller can access |
| `POST /api/firms/{fid}/clients` | owner/admin | `{name}` | `201 {id}` |
| `GET /api/firms/{fid}/members` | owner/admin | none | `[{id,email,name,role,clients:[client_id]}]` |
| `POST /api/firms/{fid}/members` | owner/admin | `{email, role: admin\|accountant\|client, name?, password?, client_id?}` | `201 {id}`. Creates the account if new (temporary password), adds membership, optional assignment. A `client` role requires `client_id` |
| `POST /api/clients/{cid}/assignments` | owner/admin | `{user_id}` | `201`. The user must be a member of this firm; a client user can have only one client |
| `DELETE /api/clients/{cid}/assignments/{uid}` | owner/admin | none | `{ok}` |
| `POST /api/clients/{cid}/documents` | assigned | multipart `files[]` (≤20), `simulate?` | `202 {accepted:[{id,status,filename,duplicate}], rejected:[{filename,reason}]}` |
| `GET /api/clients/{cid}/documents` | assigned | none | `[{id, filename, status, status_label, stage, attempts, max_attempts, error_stage, last_error, page_count, progress, ...}]` |
| `GET /api/documents/{id}` | assigned | none | status as above + `events:[{at,event,detail}]` |
| `POST /api/documents/{id}/retry` | assigned | none | `{ok}` for a failed document. Resumes at the failed stage |
| `GET /api/documents/{id}/extraction` | assigned | none | **Extraction contract** (below). 409 while extraction is unfinished |
| `GET /api/clients/{cid}/export` | assigned | none | `{client, exported_at, documents:[extraction contract]}` for Ready documents |
| `GET /api/documents/{id}/file` | assigned | none | original bytes |
| `GET /api/documents/{id}/pages/{n}/image?hl=x0,y0,x1,y1&crop=0\|1` | assigned | none | PNG page with the bbox highlighted (or a crop around it) |
| `POST /api/clients/{cid}/chat` | assigned | `{question, document_ids?}` | **Answer contract** (below). Stored in per-user, per-client history |
| `GET /api/clients/{cid}/chat` | assigned | none | `[{role, content, payload, created_at}]` for this user in this client only |
| `POST /api/clients/{cid}/search` | assigned | `{question, document_ids?}` | ranked raw evidence `[{doc_id, filename, page_no, bbox, kind, section, text, ctx_before, ctx_after, coverage, score, matched}]` |
| `GET /api/metrics` | user | none | queue depth, oldest queued age, processing, failures, OCR stats, query p50/p95, cache stats, caller's firms' status counts |

### Extraction contract (`GET /api/documents/{id}/extraction`)

```jsonc
{
  "document": {"id": "doc_…", "filename": "…", "mime": "application/pdf", "status": "ready", "page_count": 2, "client_id": "cli_…", "firm_id": "firm_…"},
  "doc_type": "invoice",                       // invoice|credit_note|debit_note|gst_registration|register|agreement|notice|document
  "pages": [{
    "page_no": 1, "width": 595, "height": 842, // PDF points, origin top-left
    "method": "text",                          // text | ocr | mixed (text layer + OCR of image regions)
    "transcription": "TAX INVOICE\nSold By:\n…",  // reading order; tables as "a | b | c" rows
    "blocks": [
      {"type": "line", "text": "…", "bbox": [x0,y0,x1,y1], "conf": 1.0, "src": "text", "annotation": false, "flagged": false, "cells": [{"text","bbox"}]},
      {"type": "table", "columns": [{"key":"description","label":"Description"}, …], "header_bbox": […],
       "rows": [{"cells": {"description": "…", "qty": "120", …}, "cell_boxes": {…}, "bbox": […], "conf": 1.0, "flagged": false}],
       "totals": [{"label": "Grand Total", "value_text": "3,81,140.00", "bbox": […], "text": "Grand Total | 3,81,140.00"}],
       "complete": true, "continued": false}
    ],
    "flags": [{"page": 1, "reason": "low_ocr_confidence|ambiguous_characters|illegible_region", "bbox": […], "confidence": 0.76,
               "ocr_candidate": "3.", "note": "OCR reading shown for review only; not used as data"}]
  }],
  "structured": {
    "doc_type": "invoice",
    "parties": [{"role": "seller|bill_to|ship_to|manufacturer|gst_registrant|register_entry", "name": "…", "gstin": "…|null",
                 "name_anchor": {"page","bbox","text"}, "gstin_anchor": {…}|null, "method": "label|statement|table-row|heuristic:header-issuer", "item": "…?"}],
    "key_values": [{"key": "Invoice No", "value": "KST/2026-27/0418", "anchor": {"page","bbox","text"}}],
    "invoice": {
      "vendor": {"value": "…", "anchor": {…}}, "vendor_gstin": {…}, "bill_to": {…},
      "invoice_number": {…}, "date": {"value": "2026-11-14", "raw": "14/11/2026", "anchor": {…}}, "currency": {…},
      "line_items": [{"description": "…", "hsn": "7214", "quantity": 120.0, "unit": "Nos", "unit_price": 845.0, "amount": 101400.0,
                      "anchor": {"page": 1, "bbox": […], "text": "row text"}, "flagged": false}],
      "rows_sum": 323000.0, "subtotal": {…}, "taxes": [{"label","value","anchor"}], "total": {"value": 381140.0, "anchor": {…}}
    },
    "warnings": [{"type": "total_mismatch|row_arithmetic_mismatch|row_has_flagged_cells|rows_missing_amount|total_missing|currency_missing|currency_inferred|regions_flagged_for_review", "detail": "…", "page": 1, "bbox": […]}],
    "flags": [ /* all page flags */ ]
  }
}
```

Rules: a missing value is `null`, never `0`. A flagged OCR cell becomes `[UNCLEAR]` in the table, `null` in the field, and adds a warning. A total mismatch is reported with the displayed and computed values and is **never corrected**.

### Answer contract (`POST /api/clients/{cid}/chat`)

```jsonc
{
  "answer": "**Q1. Who supplied our steel?**\n- **steel**: supplied by **Orion Metals …** [1][2]\n…",
  "status": "answered|partial|not_found",
  "mode": "extractive|llm:<model>",
  "conflict": false,
  "parts": [{"question": "who manufactured it", "intent": "supplier|manufacturer|gstin|bill_to|search", "status": "…", "text": "…"}],
  "citations": [{"n": 1, "doc_id": "doc_…", "filename": "…", "page": 1, "bbox": [x0,y0,x1,y1], "text": "exact source passage or row",
                 "kind": "fact|table_row|text|annotation|totals", "role": "seller|manufacturer|gst_registrant|line item|…",
                 "section": "14. TEMPERATURE-CONTROLLED SERVICES", "context_before": "…", "context_after": "…"}],
  "cache": {"status": "hit|miss", "key": "e3fabfcf…", "index_version": 4},
  "index": {"ready": 10, "pending": 1, "failed": 1},   // pending documents are NOT searched
  "took_ms": 6.1
}
```

A citation's navigable link (UI): `#/c/{client_id}/doc/{doc_id}/p/{page}?hl=x0,y0,x1,y1`. Opening it loads the page through the access-checked image endpoint.

## 4. Access checks

```
client_for(user, client_id):
    client = clients[client_id]                         else DENY
    role   = memberships[user, client.firm_id]          else DENY   # other firm
    if role in (owner, admin): ALLOW                                # whole firm
    if role in (accountant, client) and (client_id, user) in assignments: ALLOW
    DENY                                                            # same firm, unassigned

doc_for(user, doc_id):  doc = documents[doc_id] else DENY; client_for(user, doc.client_id); assert doc.firm_id == client.firm_id
```

| Surface | Check |
|---|---|
| documents list/upload/status/retry, extraction, file, page image, export | `client_for` / `doc_for` |
| chat, chat history, search | `client_for`. Every `document_ids` entry goes through `doc_for` **and** must belong to the same client, otherwise 404 |
| firm admin (clients, members, assignments) | `role in (owner, admin)` in that firm |
| signup | creates a new firm; it never touches existing memberships |
| SQL | search and facts always filter `client_id = ?` and `status = 'ready'` |
| cache | key includes `firm_id`, `client_id` |

The tests in `tests/test_access.py` hit **every** client-scoped route as (a) a member of another firm and (b) an unassigned member of the same firm.

## 5. Job states, retries and recovery

```mermaid
stateDiagram-v2
    [*] --> Queued: upload accepted (202 + id)
    Queued --> Processing_extraction: claim (atomic UPDATE, lease 5 min, attempts+1)
    Processing_extraction --> Processing_indexing: pages + extraction committed (stage=indexing)
    Processing_indexing --> Ready: one transaction — replace chunks, status=ready, client.index_version++
    Processing_extraction --> Queued: transient error and attempts < max (backoff 2s·2^(n-1))
    Processing_indexing --> Queued: transient error and attempts < max (resumes at indexing)
    Processing_extraction --> Failed_extraction: permanent error (damaged, unsupported, >60 pages) or attempts exhausted
    Processing_indexing --> Failed_indexing: attempts exhausted
    Processing_extraction --> Queued: lease expired (worker died / restart)
    Processing_indexing --> Queued: lease expired
    Failed_extraction --> Queued: manual retry (attempts reset)
    Failed_indexing --> Queued: manual retry (extraction kept)
    Ready --> [*]
```

UI labels: `Queued`, `Processing (extraction, page 3)`, `Processing (indexing)`, `Queued (retry 1/3 pending after indexing error)`, `Ready`, `Failed (extraction)`, `Failed (indexing)`. Every transition is written to `job_events` and shown in the document's Log.

**Claim (fairness + lease):**
```sql
SELECT d.* FROM documents d
WHERE d.status='queued' AND d.next_run_at<=:now
  AND (SELECT COUNT(*) FROM documents x WHERE x.firm_id=d.firm_id AND x.status='processing') < :per_firm_cap
ORDER BY (SELECT COUNT(*) FROM documents x WHERE x.firm_id=d.firm_id AND x.status='processing'), d.next_run_at, d.created_at
LIMIT 1;   -- then UPDATE … SET status='processing', attempts=attempts+1, lease_until=now+300 WHERE id=? AND status='queued'
```
This runs inside `BEGIN IMMEDIATE`, so two workers can't claim the same job.

| Rule | Value |
|---|---|
| Max attempts | 3 per job (`MAX_ATTEMPTS`), counted at claim time, so a crash loop also ends |
| Backoff | `RETRY_BASE_SECONDS · 2^(attempt-1)` → 2 s, 4 s |
| Permanent errors | `PermanentError`: unreadable/damaged file, no pages, no readable text, too many pages → Failed at once |
| Transient errors | anything else (OCR engine error, DB lock, simulated fault) |
| Lease | 300 s, extended after every page. A sweep every 30 s re-queues expired leases. On boot, every `processing` job is re-queued |
| What survives a restart | everything in SQLite: users, firms, files, queue state, pages, extractions, index, chat history. In-flight work restarts at its last committed stage. Lost: the in-memory answer cache and metrics counters |
| Fault injection (demo) | upload field `simulate=transient_extraction\|transient_indexing` (fails on attempt 1 only) or `permanent_indexing` (fails every attempt). Cleared by manual retry |

## 6. Deduplication and idempotency

| Case | Behaviour |
|---|---|
| Same bytes, same workspace (any filename) | `sha256` hit on `UNIQUE(client_id, sha256)` → returns the **existing** document id with `duplicate: true`. Nothing new is stored or indexed |
| Same bytes, different workspace | A separate document (workspaces never share records) |
| Same filename, different bytes | A new document (identity is content, not name) |
| Concurrent identical uploads | The unique constraint makes the loser re-read and return the winner's id. Its temp file is deleted |
| Retry after partial writes | Extraction does `DELETE pages WHERE doc_id` and `INSERT OR REPLACE extractions` in one transaction. Indexing does `DELETE chunk_fts/chunks WHERE doc_id`, inserts, and sets Ready in **one** transaction. Re-running any stage gives identical row counts (`test_reindex_is_idempotent`) |

## 7. Extraction details and citation mapping

1. **Open.** A PDF goes to PyMuPDF. PNG/JPEG is verified with Pillow (truncation, decompression-bomb guard), then wrapped into a 1-page PDF (1 px = 1 pt), so every input shares one coordinate system.
2. **Segments.** On a text page, the PDF text spans are joined into lines, and split where the gap is over 12 pt (table cells), keeping bold and size. On a page with under 25 chars of text, the whole page is OCR'd. A large image (≥2% of the page) on a text page gets region OCR and is marked `annotation`.
3. **OCR.** Pages render at `min(150, 1700·72/width)` dpi. RapidOCR returns quads with confidence, mapped back to points: `x_pt = clip.x0 + x_px·72/dpi`.
   - `conf < 0.85` or suspicious glyphs → `flag`.
   - Ink with no text: cells of 12 px with >12% ink, outside OCR boxes, grouped as connected components. Components ≥3 cells in both directions, aspect ≤10 and fill >0.45 become `illegible_region`, so table rules are ignored.
4. **Rows.** Segments are grouped by vertical overlap (>50% of the smaller height).
5. **Tables.** A header row has ≥3 segments with ≥3 known column keywords, or ≥2 keywords with all but one cell known. Cells are assigned to the column whose x-range overlaps them, or whose right edge is nearest (right-aligned numbers). A single-cell row under the description column is a wrapped description. Rows matching total words (`sub total|taxable value|cgst|…|grand total`) are totals. A table without totals that reaches the page bottom continues on the next page when the first rows align to the same columns.
6. **Reading order.** Outside tables, look for a gutter x in the middle 40% of the page: no segment edge within 9 pt, and the longest run of ≥3 rows with content on both sides and nothing crossing. If found, read the left column then the right, with crossing rows as separators. **Exception:** if ≥70% of the left-side rows look like labels, the page is a form and stays row-wise.
7. **Citations.** Every field, line item, party, total, flag and chunk keeps `{page (1-based), bbox [x0,y0,x1,y1] in points, text}`. The page-image endpoint draws that bbox scaled by `dpi/72`. `crop=1` returns the region plus margin (a highlighted crop). The anchor `text` is the exact source line or row, a verifiable text anchor.

## 8. Retrieval and answering

**Chunks** (≈ one clause, row or fact each):

| Kind | Contents |
|---|---|
| `text` | a numbered clause or paragraph. A new chunk starts at a clause number, a vertical gap >8 pt, or 600 chars |
| `table_row` | `Column: value; …` |
| `totals` | the table's total lines |
| `fact` | a role fact from extraction, e.g. "Seller / supplier: X; GSTIN …", anchored at the name |
| `annotation` | OCR'd image-region text, kept separate from typed text |

Each chunk carries its section heading (numbered or upper-case heading) and the previous and next chunk of the same kind as `ctx_before` / `ctx_after`. Flagged and illegible text is never indexed.

**Ranking:**

1. Query → concepts (stop words removed). Each concept expands to variants via a small domain synonym table (deadline→within/period/days/hours, timber→wood/plywood, supplied→seller/sold, …). Hyphenated terms become phrases.
2. FTS5 `MATCH` with an OR of all variants, filtered `client_id=? AND status='ready'` (and an optional doc filter), top 200 by `bm25(text 1.0, section 0.5, meta 0.3)`.
3. Each concept gets a weight: `idf(c) = ln((N+1)/(df+0.5)) + 0.5` over the workspace's ready chunks. A word absent from the corpus weighs most.
4. `coverage = Σ idf(matched concepts) / Σ idf(all concepts)`, using a stemmed check over text + section + meta.
5. `score = 2·coverage + 0.5·bm25/best_bm25`.
6. The answer requires `coverage ≥ 0.55`, otherwise **"Not found in the indexed documents."**

This is why clause 14.3 (all concepts) beats clause 2.1 (no "temperature-controlled") although both say "claim … delay … within".

**Answer engine:**

| Step | Rule |
|---|---|
| Split | on `?` and on `, and`/`and` before a wh-word ("Who supplied X, who manufactured it, and what GSTIN …" → 3 parts). Imperatives like "Cite …" are dropped; citations are always separate anyway |
| Intent | `gstin` > `manufacturer` > `supplier` > `bill_to` > `search` |
| `supplier` | items parsed from the object ("steel stock, timber and safety shoes"). Matched against invoice line-item **head** descriptions (text before the first comma or parenthesis, so "Safety shoes, steel toe" is not steel), with synonyms. Answer = that invoice's **seller**, citing the seller name and the line rows. Credit-note lines are shown as returns, not supplies |
| `manufacturer` | only explicit manufacturer statements ("Make: X", "Manufacturer of items 1-2: X") on documents containing the asked-about items. Otherwise "Not found … a seller is not assumed to be the manufacturer" |
| `gstin` | resolves the target role (the manufacturer from the previous part, "the timber supplier", bill-to, or a name in the question). Looks up GSTINs on parties with an **identical normalised legal name**, ordered by source preference: "listed on" → the bill; "belongs to" → the registration certificate. Different GSTINs → conflict. Similar names (Jaccard ≥0.4) are listed as "Not used" |
| `search` | best clause, best sentence inside it, citation with section and context |
| Conflicts | durations stated by passages from **different documents** (or with precedence words like *notwithstanding* / *amend*) are all listed with citations. The documents' own precedence language is quoted. Nothing is silently chosen |
| LLM (optional) | rewrites the draft. Output must cite only provided `[n]`, otherwise the extractive answer is kept |

## 9. Reuse cache (repeat queries)

| Property | Value |
|---|---|
| What is reused | the assembled answer: retrieval + facts + cited context, keyed per question |
| Key | `sha256(firm_id, client_id, sorted(document_ids), normalised question (lower-cased alphanumeric tokens), client.index_version, answer mode + model, PIPELINE_VERSION)[:24]` |
| Scope | per firm and client workspace (both in the key). History is per user + client and never shared |
| Limits | LRU, 256 entries, TTL 600 s, in process |
| Invalidation | a document becoming Ready increments `clients.index_version` **in the same transaction** that makes it searchable, so the next query computes a new key (old entries age out unused). A changed document filter, a model change (`mode`) or a ranking/answer code change (`PIPELINE_VERSION`) changes the key. The version is read **before** computing, so a result is never stored under a newer version than the data it saw |
| Visible to the user | each answer shows `cache hit/miss`, the key prefix and `index vN`. `/api/metrics` shows hits and misses |

## 10. Upload-to-search sequence

```mermaid
sequenceDiagram
    autonumber
    actor A as Accountant (firm A, client Juniper)
    participant API
    participant DB as SQLite (WAL)
    participant FS as File store
    participant W as Worker
    participant OCR as RapidOCR

    A->>API: POST /api/clients/{cid}/documents (files)
    API->>DB: client_for(user, cid)  ✔ member + assigned
    API->>API: magic bytes, size, sha256
    API->>DB: SELECT … WHERE client_id=cid AND sha256=h
    alt duplicate
        API-->>A: 202 {id: existing, duplicate: true}
    else new
        API->>FS: write files/{firm}/{cid}/{doc}.pdf
        API->>DB: INSERT documents(status=queued, stage=extraction), job_events(queued)
        API-->>A: 202 {id, status: queued}
    end
    loop every 2 s
        A->>API: GET /documents (status)
    end
    W->>DB: BEGIN IMMEDIATE, fair claim, status=processing, lease, attempts+1
    W->>FS: read original
    W->>W: text layer segments per page
    opt page without text layer / image region
        W->>OCR: render + recognise
        OCR-->>W: boxes + confidence (low → flagged)
    end
    W->>W: rows → tables → reading order → fields + warnings
    W->>DB: TX: replace pages + extraction, stage=indexing, event extracted
    W->>W: build clause/row/fact chunks
    W->>DB: TX: replace chunks + FTS rows, status=ready, clients.index_version++, event ready
    Note over DB: document becomes searchable atomically.<br/>Earlier Ready docs stayed searchable throughout.
    A->>API: POST /api/clients/{cid}/chat {question}
    API->>DB: client_for ✔, read index_version
    API->>API: cache key (…, index_version) → miss
    API->>DB: FTS MATCH … AND client_id=cid AND status='ready'
    API-->>A: answer + citations {doc, page, bbox, passage, context} + cache info
```
