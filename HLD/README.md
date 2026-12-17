# Practice Desk: High-Level Design

This document has two parts. The first describes what runs in the deployed prototype. The second, from [Production-scale assumptions](#production-scale-assumptions) on, describes how the same design scales to thousands of accountants across independent firms. Low-level contracts, data model and state machines are in [`../LLD/README.md`](../LLD/README.md).

## 1. System overview (with tenant boundaries)

```mermaid
flowchart LR
    subgraph Browser["Browser (one session per tab)"]
        UI["Static UI<br/>firm + client switcher,<br/>upload, status, inspector, chat"]
    end

    subgraph API["API service (stateless, FastAPI)"]
        AUTH["Auth: bearer session"]
        ACL["Access check<br/>core.client_for(user, client)<br/>= member of firm AND<br/>(owner/admin OR assigned)"]
        UP["Upload: validate, sha256,<br/>dedup per client, store, enqueue<br/>→ 202 + document id"]
        Q["Chat / search:<br/>answer engine + cache"]
        EV["Evidence: page image + bbox,<br/>original file, JSON export"]
    end

    subgraph Work["Background workers (separate pool)"]
        CLAIM["Fair claim<br/>(per-firm cap, lease)"]
        EXT["Extraction<br/>text layer → OCR only where needed<br/>→ layout → fields"]
        IDX["Indexing<br/>clause / row / fact chunks<br/>atomic swap + status=ready<br/>+ client.index_version++"]
    end

    subgraph Store["Storage"]
        DB[("Metadata + jobs + pages +<br/>extractions + chunks + FTS5<br/>(SQLite WAL in prototype)")]
        FS[("Original files<br/>files/{firm}/{client}/{doc}")]
        CACHE[("Answer cache<br/>key includes firm, client,<br/>filter, index_version, model")]
    end

    UI -->|HTTPS + Bearer| AUTH --> ACL
    ACL --> UP & Q & EV
    UP --> FS & DB
    CLAIM --> EXT --> IDX
    DB <--> CLAIM
    EXT --> DB
    IDX --> DB
    Q --> CACHE
    Q -->|"WHERE client_id = ? AND status = 'ready'"| DB
    EV --> FS
    Q -.->|optional, timeout 12s, fallback| LLM["LLM (Gemini), server-side key"]

    classDef boundary stroke:#d97706,stroke-width:2px;
    class ACL boundary;
```

Tenant boundaries are enforced in three places:

1. **Every client-scoped route** resolves the client (or the document's client) through `core.client_for`. Anything outside the caller's firm, or a client they are not assigned to, returns the same `404 Not found or access denied`, so ids from other firms can't be probed.
2. **Every query** carries `client_id` (and the document's `firm_id` is checked against the client's firm). The search SQL filters `chunks.client_id = ? AND documents.status = 'ready'`, and the answer engine loads facts with the same filter.
3. **Every reuse**: the cache key contains `firm_id`, `client_id`, the document filter and the client's `index_version`, so no answer can cross workspaces or outlive a newly Ready document.

## 2. Request flows

| Flow | Path | Latency in prototype |
|---|---|---|
| Upload | validate (magic bytes, size, type) → sha256 → per-client dedup → write file → insert `documents(status=queued)` → **202 with document id** | ~tens of ms per file. No OCR on this path. |
| Processing | worker claims (lease) → extraction (text layer; OCR only for scanned pages and image regions) → commit pages + fields → indexing → one transaction: replace chunks, `status=ready`, `index_version++` | text page under 0.1 s, OCR page ≈3–4 s on one CPU core |
| Chat | ACL → cache lookup → split question → role facts (supplier/manufacturer/GSTIN) or clause retrieval (FTS5 BM25 + coverage re-rank) → cited answer or "Not found" → cache store | 5–15 ms extractive, under 1 ms on a cache hit |
| Evidence | ACL → render page PNG with highlighted bbox (or crop) / original file / JSON export | 50–150 ms per page render |

## 3. Extraction strategy: one pipeline, three input kinds

| Input | What runs | Why |
|---|---|---|
| Clean text PDF | PyMuPDF text layer → line segments with bboxes | Exact text and coordinates, no OCR cost |
| Dense tables (invoices, 173-row register) | same segments → row grouping → header-keyword table detection → column assignment by header x-ranges → continuation across pages | Keeps header↔row↔total relationships. Total rows are recognised and checked against the row sum; mismatches are reported, never fixed |
| Scans, photos, handwriting | page rendered (≤150 dpi, ≤1700 px wide) → RapidOCR (ONNX, CPU) with an English recogniser → same layout steps | OCR is the only expensive step. It runs **only** when a page has no usable text layer, or on large image regions of a text page (stamps, notes) |
| Ambiguous / illegible | low OCR confidence (<0.85) or suspicious glyphs → `[UNCLEAR]`. Ink blobs with no recognised text → `[ILLEGIBLE REGION]` | Flagged with page + bbox for review. Never used as field values or indexed |

Reading order is column-aware: a vertical gutter is detected per region, except for label/value forms, which stay row-wise. Tables are read row-wise. Failures are classed as **permanent** (damaged or unsupported input: fail now, no retry) or **transient** (OCR engine error, lock timeout: retry with backoff).

---

## Production-scale assumptions

| Quantity | Assumption | Derivation |
|---|---|---|
| Firms | 5,000 independent practices | Mix of solo accountants and firms of 2–50 |
| Accountants | 20,000 seats, 6,000 concurrently active at the filing-week peak | 30% peak concurrency |
| Document inflow | 300k documents/day in filing week, about 3 pages each → **900k pages/day** | 15 docs per seat per day |
| Peak ingest | 3× the hourly average → **≈31 pages/s**, of which ~40% need OCR → **≈12.5 OCR pages/s** | Uploads cluster in working hours and deadline days |
| Query traffic | 120k questions/day → **≈5 q/s average, 15 q/s peak** | 20 questions per active accountant per day |
| Largest tenant | one firm can upload 5,000 pages in a burst | e.g. a client's year of bills |
| Data growth | ~300 KB/doc → **90 GB/day** of originals in peak weeks. Chunks ≈ 25 per page | |

### Capacity plan

| Tier | Sizing at peak | Scales on |
|---|---|---|
| API (stateless) | 4–6 small instances (2 vCPU) | CPU and p95 latency |
| Text extraction + indexing workers | 4 instances | queue depth of the `extract_text` and `index` stages |
| **OCR workers (separate pool)** | 12.5 pages/s × 3.5 s/page ≈ **45 busy cores**, provisioned to 60 (spot/preemptible) or 2–3 GPU nodes | OCR queue depth and oldest-job age |
| Metadata DB | Postgres primary + 1 read replica, partitioned by `firm_id` | connections, IOPS |
| Search | OpenSearch (BM25, optional vectors), routing key = `firm_id`, filter = `client_id` + `status=ready` | shard size (~30 GB) and query p95 |
| Object storage | S3/GCS, prefix `firm/client/doc` | none (managed) |
| Cache | Redis, 2 GB, LRU | hit rate |

What scales **separately**: API vs workers, and within workers **OCR vs text extraction vs indexing**. Text-layer documents never queue behind scans.

## Detecting a growing backlog or slower queries

Exposed today at `GET /api/metrics`; in production these become Prometheus series with alerts.

| Signal | Prototype field | Alert |
|---|---|---|
| Queue depth per stage | `queue_depth`, `processing` | growing for 10 min while workers are at max |
| **Oldest queued job age** | `oldest_queued_age_s` | > 5 min (upload→Ready SLO is 10 min at p95) |
| Per-firm backlog | `my_firms` (status counts per firm) | one firm holds > 20% of the queue: switch it to the bulk lane |
| Failures by stage | `failed_last_hour`, `error_stage` | extraction or indexing failure rate > 2% |
| OCR throughput / cost | `ocr.regions`, `ocr.avg_seconds` | avg s/page up 50% (model or CPU starvation) |
| Query latency | `query_ms.p50`, `query_ms.p95` | p95 > 1.5 s extractive / 6 s with LLM |
| Cache effectiveness | `answer_cache.hits/misses` | hit rate drop after deploy (key bug) |

Autoscaling: OCR workers scale on `oldest_queued_age` and depth per stage, not on CPU. API scales on request p95.

## Bounding OCR so one firm cannot starve the others

1. **Per-firm concurrency cap** (implemented: `PER_FIRM_CONCURRENCY`, default 1 in the demo). The claim query skips firms already at their cap.
2. **Fair ordering** (implemented): among eligible jobs, the firm with the fewest running jobs goes first, then oldest first. A busy firm's 500-file batch interleaves with a solo accountant's single bill instead of blocking it (see `tests/test_jobs.py::test_fair_claim_prefers_firm_with_nothing_running`).
3. **Hard input limits** (implemented): 25 MB, 60 pages per file, 20 files per batch, 100 documents per workspace.
4. Production additions:
   - a per-firm **OCR page token bucket** (e.g. 300 pages/min, burst 1,000), plan-dependent;
   - an **interactive lane** (≤3 pages, single uploads) and a **bulk lane**;
   - weighted round-robin across firm queues in the dispatcher.

## When OCR or a model dependency is slow or unavailable

| Dependency | Behaviour |
|---|---|
| OCR engine errors or crashes | The job is retried with exponential backoff (2 s, 4 s, …) up to `MAX_ATTEMPTS=3`, then marked **Failed (extraction)** with the error. The user can retry manually. Other jobs keep flowing, and text-layer documents need no OCR. |
| OCR slow | Lease (5 min) is extended after every page. If a worker dies, the lease expires and the job is re-queued; attempts are already counted, so a crash loop ends in Failed. In production a circuit breaker pauses the OCR lane when the error rate spikes, while text extraction, indexing and search continue. |
| LLM (optional) slow or down | 12 s timeout. Any error or invalid output (citations not in the evidence set) falls back to the extractive answer. The LLM is never needed to answer. |
| Search/index store down | Chat returns an error. It never returns a partial index labelled as complete. Every answer reports `index.pending` (documents not yet searchable). |

## Storage, indexing and cost trade-offs

| Decision | Chosen | Alternative | Trade-off |
|---|---|---|---|
| Extraction | Text layer first, OCR only on pages and regions that need it | OCR every page | About 60% fewer OCR pages, and exact text and coordinates for digital PDFs |
| OCR engine | Self-hosted RapidOCR (PP-OCR, ONNX, CPU) | Managed OCR (Textract / Document AI ≈ $1.5 per 1k pages) | At 360k OCR pages/day, managed costs ≈ $540/day with better handwriting. Self-hosted CPU on spot instances is ≈ $60–100/day. The plan is self-hosted by default, with an opt-in managed lane for documents flagged illegible. |
| Retrieval | BM25 (FTS5 / OpenSearch) on clause-sized chunks + IDF-weighted concept coverage + domain synonyms | Dense embeddings | No embedding cost or vector RAM (25 chunks/page × 900k pages/day ≈ 22M vectors/day). Exact identifiers (GSTINs, invoice numbers) match perfectly. Paraphrased questions need the synonym table, so hybrid BM25 + vectors is the next step (see EVALUATION limitation). |
| Answers | Extractive, rule-based roles from anchored facts. Optional LLM rewrite | LLM-first RAG | Deterministic, cheap, no hallucinated GSTINs. Less fluent; the LLM rewrite fixes fluency when a key is configured. |
| Index layout | One logical index, every row tagged `firm_id` + `client_id`. Production routing by `firm_id` | Index per client | Thousands of tiny indexes are expensive to operate. Routing keeps one firm's queries on one shard. |
| Page images | Rendered on demand from the original | Pre-render every page | Saves storage. Cached at the CDN/browser (private, 5 min) |
| Prototype store | SQLite WAL + local files | Postgres + S3 | Zero-ops free hosting. The schema is portable. See below for what is lost on restart. |

## Prototype vs production mapping

| Concern | Prototype (deployed) | Production |
|---|---|---|
| Jobs | `documents` table as a durable queue, atomic claim + lease, in-process worker threads | Postgres outbox → SQS/Redis Streams per stage, workers in separate deployments |
| Persistence | SQLite + files on the container disk. Render free instances have **ephemeral disk** and sleep after 15 min idle: a restart reseeds the demo | Postgres + S3 with backups |
| Auth | email + password (scrypt), bearer sessions in sessionStorage | SSO/OIDC, MFA, invitations by email |
| Secrets | env vars on the host (`GEMINI_API_KEY`, `DEMO_PASSWORD`) | Secret manager |
| Observability | `/api/metrics`, `job_events` audit log | Prometheus + OpenTelemetry traces + alerting |
