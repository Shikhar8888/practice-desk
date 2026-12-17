# Practice Desk: document intelligence for accounting practices

A small, end-to-end multi-tenant SaaS:
- Firms sign up, create client workspaces, and invite or assign people.
- Accountants upload invoices, bills, notices and agreements (PDF/PNG/JPEG) and watch them process in the background.
- They inspect the page-by-page extraction with bounding boxes, and ask evidence-backed questions that cite the exact document, page and region.

| | |
|---|---|
| **Live demo** | https://practice-desk-cd5r.onrender.com (free tier: first visit after 15 min idle takes ~1 min to wake, then ~1 min to re-process the demo documents. Demo password is in the private submission form) |
| **High-level design** | [`HLD/`](HLD/README.md): system diagram with firm/client boundaries, scale assumptions, capacity plan, backlog signals, OCR fairness, cost trade-offs |
| **Low-level design** | [`LLD/`](LLD/README.md): API and output contracts, data model, access checks, job states, retry/dedup rules, citation mapping, upload-to-search sequence |
| **Evaluation** | [`EVALUATION.md`](EVALUATION.md) (14 repeatable checks + implementation note + limitations) and [`EVALUATION_RESULTS.md`](EVALUATION_RESULTS.md) (latest run) |

## Demo tenants (seeded on an empty database)

| Firm | Person | Role | Can access |
|---|---|---|---|
| Banyan Ledger LLP | priya@banyanledger.test | owner | Juniper Transit, Meridian Venue Works |
| Banyan Ledger LLP | asha@banyanledger.test | accountant | Juniper Transit |
| Banyan Ledger LLP | vikram@banyanledger.test | accountant | Meridian Venue Works |
| Banyan Ledger LLP | accounts@junipertransit.test | client user | Juniper Transit (upload + chat only) |
| Kestrel Tax Partners | kiran@kestreltax.test | owner | Cedar Fulfilment |

All demo users share the password set in `DEMO_PASSWORD` (given privately for the hosted demo). Each browser **tab** keeps its own session, so you can sign in as Asha in one tab and Vikram in another.

### A five-minute walkthrough

1. **Extraction.** Log in as Priya, then go to *Juniper Transit* → *Inspect extraction*.
   - `kaveri_steel_invoice_text.pdf`: a text PDF whose table continues onto page 2, with a handwritten "Paid via NEFT" note on page 2 shown as an *annotation*.
   - `western_ghats_timber_scan.png`: a scan. The smudged word is flagged `[ILLEGIBLE REGION]`, and a low-confidence cell shows as `[UNCLEAR]` with a red box.
   - `surestep_safety_shoes_scan.pdf`: the displayed subtotal is 1,200 more than its rows, reported under *Warnings*.
   - *Download JSON* gives the full export.
2. **Long agreement.** Log in as Kiran → *Cedar Fulfilment* → *Ask*: "What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it?"
   - Expected: clause 14.3 on page 15 (72 hours), the notice's 7 days, and why they differ.
   - Click a citation to see the highlighted region on the page.
   - "What is the penalty for late payment of invoices under the agreement?" → *Not found in the indexed documents*.
3. **Background work.** In *Documents*, upload any PDF/scan. It appears as *Queued → Processing (extraction, page n) → Ready* while chat keeps working.
   - Upload the same file again: *identical file already in this workspace*, no new record.
   - Upload `fixtures/cedar_fulfilment/damaged_scan.pdf`: it shows *Failed (extraction)*, and the others are unaffected.
   - Choose *Simulate: transient indexing error* to watch a retry in the job *Log*.
4. **Tenancy.** As Asha (Juniper) and Vikram (Meridian), in two tabs, ask "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer?"
   - Meridian: Orion (distributor/seller), Arcadia (manufacturer), and GSTIN 24AADCA8890P1Z3 from the REG-06 certificate.
   - Juniper: Kaveri, with "manufacturer not stated".
   - Paste a Juniper citation link into Vikram's tab, or into Kiran's (other firm): access denied.
5. **Ops.** The *Ops* tab shows queue depth, oldest queued job age, query p50/p95 and cache hits.

## Run locally

Requires Python 3.12 (3.10+ should work).

```bash
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                 # optional; or just export DEMO_PASSWORD
DEMO_PASSWORD=choose-a-password uvicorn app.main:app --port 8000
# open http://localhost:8000 and log in with a demo email + that password
```

With Docker:

```bash
docker build -t practice-desk .
docker run -p 7860:7860 -e DEMO_PASSWORD=choose-a-password practice-desk   # http://localhost:7860
```

Without `DEMO_PASSWORD` nothing is seeded. Use *Start a practice* to sign up and build your own firm from scratch.

### Tests and evaluation

```bash
pytest -q                 # 37 tests: tenancy on every route, dedup, status transitions, retries, recovery, extraction, retrieval, cache
python scripts/eval.py    # 14 end-to-end checks on a fresh database; prints input / expected / observed / result
python scripts/make_fixtures.py   # regenerate the synthetic fixtures (fixtures/)
```

## Configuration (`.env.example`)

| Variable | Default | Meaning |
|---|---|---|
| `DEMO_PASSWORD` | unset | seed demo firms/users/fixtures on an empty DB |
| `DATA_DIR` | `./data` | SQLite DB + uploaded files |
| `WORKERS` | 2 | background worker threads |
| `OCR_DET_MAX_PX` | 0 | longest side used for OCR text detection (0 = full size). The Dockerfile sets 1280 (with WORKERS=1, OCR_THREADS=1) for 512 MB hosts: the demo seed peaks at ~390 MB instead of ~650 MB uncapped, and all 14 eval checks still pass. 960 saves more memory but misreads the timber scan |
| `OCR_THREADS` | 0 | OCR threads (0 = one per visible core). The Dockerfile sets 1: on a shared host the container sees every core, and one thread per core roughly doubled peak memory |
| `PER_FIRM_CONCURRENCY` | 1 | max simultaneously processing jobs per firm |
| `MAX_ATTEMPTS`, `RETRY_BASE_SECONDS` | 3, 2 | retry limit and exponential backoff base |
| `MAX_FILE_MB`, `MAX_PAGES`, `MAX_DOCS_PER_CLIENT` | 25, 60, 100 | input limits |
| `ALLOW_FAULT_INJECTION` | 1 | enables the *Simulate* upload option |
| `GEMINI_API_KEY`, `LLM_MODEL` | unset, `gemini-2.5-flash` | optional server-side LLM rewrite of answers |

## Input limits

| Limit | Value |
|---|---|
| Accepted types | PDF, PNG, JPEG, checked by **magic bytes** (not the extension). Anything else is rejected with a reason |
| File size | ≤ 25 MB per file, ≤ 20 files per batch |
| Pages | ≤ 60 per document, ≤ 40 megapixels per image |
| Workspace | ≤ 100 documents per client workspace (≥ 50 PDFs as required) |

- Empty files are rejected at upload.
- Damaged, encrypted-unreadable or text-less files are accepted with an id and then **Failed (extraction)** with the parser's reason. They never retry, and other jobs are not blocked.

## API and output contract

See [`LLD/README.md` §3](LLD/README.md#3-api-contracts) for every endpoint, the extraction JSON export (`GET /api/documents/{id}/extraction`, `GET /api/clients/{id}/export`) and the chat answer format with citations. FastAPI also serves interactive docs at `/docs`.

## Project layout

```
app/            main.py (routes) · core.py (tenancy, access, ingest) · worker.py (jobs) · extract.py (layout/OCR)
                fields.py (structured data) · search.py (chunks, FTS, cache) · qa.py (answers) · llm.py (optional) · seed.py
static/         single-page UI (no build step)
fixtures/       synthetic demo files per client + extra/ (unfamiliar layout)
models/         English PP-OCRv3 recogniser (ONNX) + dictionary
scripts/        make_fixtures.py · eval.py
tests/          pytest suite
HLD/  LLD/      design documents
```

## Tools, models and APIs used (disclosure)

| Area | Tools |
|---|---|
| Web and storage | **FastAPI** / Starlette / Uvicorn / Pydantic; **SQLite** (WAL, FTS5 BM25) from the Python standard library |
| PDF and images | **PyMuPDF** (text layer, rendering, synthetic fixture generation); **Pillow**, **NumPy** |
| OCR | **RapidOCR** (`rapidocr-onnxruntime`, PaddleOCR PP-OCR models on ONNX Runtime). The bundled English recogniser `models/en_PP-OCRv3_rec_infer.onnx` and `en_dict.txt` come from the RapidOCR / PaddleOCR model releases (Apache-2.0) |
| Optional LLM | **Google Gemini API**, only when `GEMINI_API_KEY` is set server-side. Off by default; the hosted demo answers extractively |
| Development | Built with the help of an AI coding assistant (Claude); all code was reviewed and tested locally |
| Fixtures | All fixture names, GSTINs and amounts are **synthetic** and generated by `scripts/make_fixtures.py`. The handwriting uses a system script font |

Uploaded content is treated as data only. It is never executed, and it is never sent anywhere unless the optional LLM is enabled. Secrets stay server-side in environment variables.
