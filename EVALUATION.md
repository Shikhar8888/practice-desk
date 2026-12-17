# Evaluation and implementation notes

## How to reproduce

```bash
pip install -r requirements.txt
python scripts/eval.py          # fresh temp database: seeds fixtures, processes them, runs 14 checks, prints a markdown table
pytest -q                       # 37 automated tests (access, jobs/recovery, extraction, retrieval, cache)
```

Both run fully offline: no API keys and no network, with OCR models bundled in `models/`. The latest run of `scripts/eval.py` is committed as [`EVALUATION_RESULTS.md`](EVALUATION_RESULTS.md). It passes **14/14** checks (input, expected, observed for each). `pytest` passes **37/37**.

## Checks at a glance

| # | Area | What it proves |
|---|---|---|
| E1 | Extraction | Text invoice: table continued across pages, missing qty/rate stay `null` (not 0), total and anchors |
| E2 | Extraction | Scanned invoice whose printed subtotal is wrong by 1,200: reported as `total_mismatch`, not corrected |
| E3 | Extraction | Smudged handwritten word → `illegible_region` flag with bbox. A legible handwritten note → labelled annotation text |
| E4 | Extraction | Unfamiliar layout (different labels and columns, no currency label) still extracts all fields, with currency marked *inferred* |
| R1 | Retrieval | The 72-hour clause on p.15 of the 24-page agreement beats the similar generic 30-day clause on p.3 |
| R2 | Retrieval | Unanswerable question → "Not found in the indexed documents", no citations |
| R3 | Retrieval | Notice (7 days) vs agreement (72 hours): both cited, the notice's "does not amend" language shown |
| R4 | Retrieval / tenancy | Steel question in Juniper vs Meridian, separate users: different sellers. Meridian also has a manufacturer and the registration GSTIN. Juniper gets no inferred manufacturer |
| P1 | Recovery | Damaged PDF → Failed (extraction), no retries, every other job Ready |
| P2 | Recovery | Simulated transient indexing error → retry resumes at indexing (no re-OCR) → Ready |
| P3 | Dedup | Same bytes under a new name → same id, no new rows, exactly one search hit |
| P4 | Background | Firm B's OCR job runs while firm A keeps querying (12 queries, max 13 ms); the new doc is searchable once Ready |
| C1 | Reuse | Repeat query: miss → hit (same key) → miss with a higher `index_version` after a new doc becomes Ready |
| A1 | Access | A citation link gives 200 to the assigned accountant, 404 to an unassigned colleague and 404 to another firm |

Every check passed on the latest run, so there is no failure note to record. The one partial observation is in E3: the OCR candidate for the S.No cell "3." was below the confidence threshold. It was flagged instead of used, which is the intended behaviour, but it means one row's serial number shows as `[UNCLEAR]`.

## Implementation note

**Extraction.** One pipeline for all inputs. The PDF text layer gives exact text and coordinates for digital documents. OCR (RapidOCR / PP-OCR ONNX on CPU, with an English recogniser so word spacing survives) runs only on pages without a text layer or on large embedded images. It is the only expensive step and it is visible in the output (`method: text|ocr|mixed`). After that, every page takes the same path:
1. Segments are grouped into rows.
2. Tables are detected from header keywords, with cells assigned by column x-ranges.
3. Totals are recognised by label and checked against the row sum.
4. Reading order is column-aware, except for label/value forms.

Uncertainty is flagged, never guessed. A low-confidence or odd-glyph OCR cell becomes `[UNCLEAR]` (value `null`, warning added). Ink with no recognisable text becomes `[ILLEGIBLE REGION]`. Flagged text is never indexed.

**Search and answers.** Documents are indexed as small units (one clause, table row or extracted fact) with their section and neighbouring units as context. Retrieval is SQLite FTS5 BM25, re-ranked by IDF-weighted coverage of the question's concepts. That lets a precise clause deep in a long agreement beat an earlier, vaguer one, and lets a question with words absent from the workspace fall below the threshold into an honest "Not found".

Role questions (who supplied, who manufactured, which GSTIN) are answered from anchored structured facts rather than free text. That keeps seller, bill-to party, manufacturer and GST registrant apart:
- a GSTIN is attached only on an identical legal name;
- similar names are shown as "not used";
- a seller is never assumed to be the manufacturer.

Conflicting deadlines across documents are all shown, with the documents' own precedence words. An LLM is optional and only rewrites an already-cited answer; with no key, or on any failure, the extractive answer is returned.

**Failure handling.** The queue is the `documents` table: an atomic claim with a 5-minute lease and a per-firm concurrency cap with fair ordering. Extraction and indexing are separate committed stages, so a retry resumes where it failed.
- **Permanent failures** (damaged or unsupported input) fail at once.
- **Transient failures** retry with exponential backoff, at most 3 attempts.
- **Expired leases** (crash or restart) are re-queued.
- **Manual retry** is available on Failed documents.

Indexing swaps chunks and flips the document to Ready in one transaction and bumps the workspace's `index_version`. Searches never see half a document, earlier documents stay searchable throughout, and cached answers are invalidated the moment new evidence exists.

## Limitations, and what I would address next

1. **(Next) Paraphrase recall.** Retrieval is lexical with a hand-written synonym table. A question phrased very differently from the document ("how many hours do we have to complain about a late cold-chain delivery") can miss. Next step: hybrid retrieval, with BM25 plus a small local embedding model over the same clause chunks fused by reciprocal rank, while keeping the coverage threshold for "Not found".
2. **Handwriting.** OCR of handwriting is only as good as PP-OCR. A misread with high confidence (for example "recd" read as "reca") cannot be detected and is shown as text. Truly illegible ink is flagged.
3. **Tables without header keywords** (e.g. unlabeled columns) are transcribed row-wise with `|` separators but not turned into structured line items.
4. **Rule-based answering** covers supplier, manufacturer, GSTIN, bill-to and clause lookup. Other relationship questions fall back to passage retrieval; the optional LLM improves wording but not coverage.
5. **Demo hosting**: Render free instances have ephemeral disk and sleep after 15 minutes idle (first request then takes about a minute). A restart wipes uploads and reseeds the demo tenants (see README).
6. **Fixtures**: the official fixtures ZIP was not available to me, so the demo uses synthetic fixtures built to the brief's description (`scripts/make_fixtures.py`). The pipeline is not tied to them (see E4). Dropping the real files into a workspace through the UI exercises the same code.
