# moros_pipeline

Everything that talks to **moros** — the MongoDB server hosting `dome_observatory.Content`, the
corpus behind the public DOME Observatory — plus the machinery that decides what to fetch, classify
and load next.

This is *the* refresh runbook. Before it existed, the corpus had been loaded exactly once, by hand,
through MongoDB Compass, with no record of how. The corpus is refreshed every two months.

**Standalone by design.** Like `epmc_licensing/` and `mongo_landscape_export/`, this folder sits
outside the `dome_triage` package and never imports it. Its scripts run in the `tools` container
(pinned libraries, no engine), never in `pipeline`. It depends on `mongo_landscape_export/scripts/`
(for `pid.py`, `schema.py` and `citations_index.py`) and nothing depends on it: one direction only.

What running it against the real services showed (limits, throughput, failure modes) is kept in
[`docs/moros_pipeline_measurements.md`](../docs/moros_pipeline_measurements.md).

## Setup

```bash
cp .env.example .env                           # then fill in the real MONGODB_URI
export HOST_UID=$(id -u) HOST_GID=$(id -g)
docker compose run --rm tools bash             # a shell in the tools container, at the repository root
python3 moros_pipeline/scripts/verify_corpus.py   # read-only: proves the connection and prints the invariants
```

Every `python3` command on this page runs in that shell. `.env` is gitignored. The server has no
authentication, so nothing in it is a credential, but the host address is internal and stays out
of both public repositories.

## How writing to moros is kept safe

Every write goes through `moros_write.py`, which enforces four properties in code rather than in a
procedure someone has to remember:

| | |
|---|---|
| **Dry run is the default** | `--confirm` is required to write anything; `--limit N` does a real, reversible N-document trial first |
| **An allowlist of leaf field paths per mode** | A path outside the mode's set raises *before* a single write is issued. Every entry is a leaf: `$set` on a group path such as `source` would replace the whole subdocument and drop its siblings |
| **A rollback snapshot before the first batch** | The prior values of exactly the paths about to change, for exactly the `_id`s about to change, flushed to `output/rollback/<run_id>.jsonl` before anything is written. Absent-vs-null is recorded separately, so a rollback restores "this field did not exist" rather than an explicit null |
| **No delete, no drop, no whole-document replace** | Only `$set` of allowlisted leaves. `load_documents.py` can replace a whole document, but refuses when the existing one differs unless told otherwise |

The allowlists are the interesting part. `citations` cannot reach `decision_provenance` — refreshing
a number must not be able to relabel who decided a record. `enrichment` cannot reach
`llm_classification` at all, which is what makes "enrichment is additive and cannot revise a
verdict" a structural property rather than a claim about the prompt. `preprints` reaches exactly
the three Europe PMC identity fields, and `data_links` only the `data_links.*` leaves — not
`identifiers.*`, which a later, separate mode derives from them. From schema v1.6.0 the modes that
change a published value (`enrichment`, `licences`, `preprints`, `data_links`, `identifiers`) also
stamp `record_modified` on each document whose values actually change; `citations` never does, so a
count refresh never makes OAI-PMH harvesters re-fetch the corpus.

Undo any field write:

```bash
python3 scripts/moros_write.py --rollback output/rollback/<run_id>.jsonl --confirm
```

**Never drop and reimport.** Dropping `Content` destroys `positives_text` — ~3 minutes of tokenising
plus a 1.5GB read to rebuild — and while it is gone `observatory-ws` silently degrades to a regex
scan with no error logged anywhere. "Search still works" is not evidence the index is there;
`ensure_indexes.py` is.

## The scripts

| Script | What it does |
|---|---|
| `moros_client.py` | The only module that opens a connection. Read-only by shape |
| `moros_write.py` | The safe writer, plus `--rollback` replay |
| `migrate_v1_2_0.py` | The in-place v1.1.0 → v1.2.0 shape bump, with a documented constant inverse |
| `migrate_v1_4_0.py` | The in-place v1.2.0 → v1.4.0 shape bump (preprint fields + `data_links` at never-looked-up values), same constant-inverse pattern |
| `migrate_v1_5_0.py`, `migrate_v1_5_1.py` | Version-stamp migrations: v1.5.0's change lives in field values, v1.5.1's in the vocabularies |
| `migrate_v1_6_0.py` | v1.5.1 → v1.6.0: the version and one constant `record_modified` stamp on every document |
| `migrate_v1_7_0.py` … `migrate_v1_10_0.py` | One per later release, same pattern: dry run, `--confirm`, a constant inverse. The sister repository's `schema/CHANGELOG.md` says what each release changed |
| `fetch_citations.py` | Europe PMC `citedByCount`, three keyed passes, resumable, refresh-aware |
| `join_citations.py` | Joins those counts onto document `_id`s |
| `load_fields.py` | Partial `$set` of allowlisted paths on documents that already exist |
| `load_documents.py` | Upserts whole new documents; `--reverse` deletes only ids it recorded inserting |
| `ensure_indexes.py` | Idempotent index check/creation; measures whether a citation index is warranted |
| `verify_corpus.py` | The invariants, the AlphaFold acceptance probe, and the manual post-load checklist |
| `build_release_metadata.py` | A release's DCAT / schema.org description, from the verify report, into dome-ml-observatory's `metadata/` ([docs/release_metadata.md](../docs/release_metadata.md)) |
| `export_journal_for_enrichment.py` | One journal's records out of moros, as enrichment input |
| `load_enrichment.py` | An enrichment event log back into moros, in place: cleaned first, and any enrichment it supersedes kept in `enrichment_history` |
| `enrichment_clean.py` | Ingestion cleaning of closed-vocabulary values (rule set `c2`), and the generated vocabulary-gap list |
| `fetch_fulltext.py` | Europe PMC full-text flags (`inEPMC` / `inPMC`) for `load_fields.py --mode fulltext` |
| `resolve_duplicates.py` | Removes a paper loaded twice under two `_id`s, keeping the id the next fetch will mint |
| `round_summary.py` | A finished round's own figures, read off moros, for the site's processing history |
| `coverage_ledger.py` | The search space, and which (query, window) pairs are covered |
| `epmc_search.py` | Minimal cursorMark search client (a documented mirror of `ingest/epmc_client.py`) |
| `fetch_search_space.py` | Fetches only the windows not already covered |
| `build_incoming_documents.py` | Reduces a fetched window to records moros has never seen |
| `../../mongo_landscape_export/scripts/build_staged_documents.py` | Staged CSV + classification events -> documents JSONL |
| `load_fields.py --mode licences` | Backfills `source.access.license` + `open_access` on documents already loaded |
| `fetch_epmc_metadata.py` | Europe PMC identity, preprint server and data-links summary per record: batched `core` search, preprints keyed by DOI under `SRC:PPR` |
| `fetch_annotations.py` | Text-mined accession numbers per record, 8 ids per call to the annotations API — the primary link source |
| `fetch_datalinks.py` | Scholix `/datalinks` per record, for the residual text mining cannot cover (cross-references, data citations) |
| `import_textmined_bulk.py` | Europe PMC's monthly text-mined FTP dump, joined locally: cross-check and fallback, zero API calls |
| `datalinks_resources.py` | The resource catalogue: scheme / publisher / DOI prefix → a stable slug, label and category |
| `fetch_ebisearch_domains.py`, `fetch_ebisearch_xrefs.py` | EBI Search: the accepted domains dumped whole, and the entries that name each positive |
| `ebisearch_resources.py`, `link_identifiers.py` | The only accept list for EBI Search domains, and the one definition of a clean identifier |
| `build_data_links.py` | Merges every route per document (dedupe, caps, BioStudies derivation) → `pid_preprints.csv`, `pid_data_links.csv`, `pid_identifiers.csv` |
| `load_fields.py --mode preprints` / `--mode data_links` | Writes those two files through their allowlists |
| `join_journal_ids.py` | v1.10.0: the metadata pass's journal identifiers joined to document ids → `pid_journal_ids.csv` for `load_fields.py --mode journal_ids` |
| `fetch_journal_totals.py` | v1.10.0: each journal's whole Europe PMC output (total and per year) at the ledger's cutoff; `--check` says whether moros's totals are current |
| `load_journal_totals.py` | Loads those into the `JournalTotals` collection through SafeWriter (mode `journal_totals`, upsert, no delete) |

Tests: `cd scripts && python3 -m pytest .` in the `tools` container. Hermetic: no server, no network.

## Recurring batch run — new Europe PMC records, end to end

Every step is independently runnable and resumable; nothing here has to be done in one sitting.

```bash
cd scripts

# 1. Fetch only the time windows this exact query has never covered. Cross-checks moros and
#    STOPS if moros is ahead of the ledger rather than guessing which windows are safe to skip.
python3 fetch_search_space.py --dry-run
python3 fetch_search_space.py --up-to today

# 2. Reduce to records moros has never seen. Mints each record's deterministic UUID5 and drops
#    every _id already in the corpus, so only genuinely-new papers survive.
python3 build_incoming_documents.py --incoming ../output/incoming/<query-hash>

# 3. Classify them (on the host, not in the tools shell: it starts the pipeline container).
#    Paid, and gated: project the cost first, then pass it back explicitly.
#    The event log defaults to <input>_classification_events.csv beside the staged file, so
#    batches are never conflated.
docker compose run --rm pipeline dome-triage llm-classify classify \
    --scope staged_file --input /app/moros_pipeline/output/incoming_new.csv \
    --tier flash --estimated-usd <X> --confirm

# 4. Citations AND licences, in the metadata stage, before loading.
#    --with-licence switches resultType to core, which is required rather than preferred: lite
#    carries no `license` field at all. New records need both exactly once.
python3 fetch_citations.py --with-licence --input ../output/incoming_new.csv
python3 join_citations.py --citations ../output/epmc_citations.csv \
    --with-licence --corpus-from-moros --output ../output/pid_licences.csv
#    A later routine refresh wants citations ONLY -- licences do not change, and `lite` is
#    lighter: python3 fetch_citations.py --max-age-days 30

# 4b. Data links for the batch. The staged CSV already carries epmc_source / epmc_id and the
#     data-links summary (build_incoming_documents.py read them off the core search), so no
#     metadata pass is needed -- only the link fetches, then the merge. Europe PMC for every
#     record; EBI Search for the batch's positives (schema v1.5.0), which needs the events.
python3 fetch_annotations.py --input ../output/incoming_new.csv --output ../output/incoming_new_annotations.jsonl
python3 fetch_datalinks.py   --input ../output/incoming_new.csv --output ../output/incoming_new_datalinks.jsonl
python3 fetch_ebisearch_domains.py --max-age-days 30        # EBI Search: re-dumps only stale accepted domains
python3 fetch_ebisearch_xrefs.py discover --input ../output/incoming_new.csv \
    --classification-events ../output/incoming_new_classification_events.csv   # the batch's positives
python3 fetch_ebisearch_xrefs.py discover --input ../output/incoming_new.csv \
    --classification-events ../output/incoming_new_classification_events.csv --record-failures
python3 fetch_ebisearch_xrefs.py detail
python3 build_data_links.py --keys ../output/incoming_new.csv --metadata ../output/incoming_new.csv \
    --annotations ../output/incoming_new_annotations.jsonl --datalinks ../output/incoming_new_datalinks.jsonl \
    --classification-events ../output/incoming_new_classification_events.csv --shards 1 \
    --out-preprints ../output/incoming_new_pid_preprints.csv --out-data-links ../output/incoming_new_pid_data_links.csv \
    --out-identifiers ../output/incoming_new_pid_identifiers.csv

# 5. Staged CSV + classification events -> documents, through the same schema.build_document()
#    the landscape and curated paths use.
python3 ../../mongo_landscape_export/scripts/build_staged_documents.py \
    --staged ../output/incoming_new.csv \
    --events ../output/incoming_new_classification_events.csv \
    --data-links ../output/incoming_new_pid_data_links.csv \
    --identifiers ../output/incoming_new_pid_identifiers.csv

# 6. Load, index, verify.
python3 load_documents.py --input ../../mongo_landscape_export/output/incoming_new_documents.jsonl   # dry run: no --confirm
python3 load_documents.py --input ... --limit 100 --confirm    # real, reversible trial
python3 load_documents.py --input ... --confirm
python3 ensure_indexes.py && python3 verify_corpus.py

# 7. The journal totals follow the corpus cutoff: recount them (free, about an hour), then load.
python3 fetch_journal_totals.py --check
python3 fetch_journal_totals.py
python3 load_journal_totals.py --input ../output/journal_totals_<pdate>_<idate>.jsonl             # dry run, then --limit 20 --confirm, then --confirm
```

Then the manual post-load checklist below — a service restart is the only way new facet values
appear.

## Enrichment — a separate, deliberate cycle

Enrichment is **not** part of the recurring loop: it is run per cohort, when wanted, on prompt `e3`
with GLM-5.3-Flash on the EMBL-EBI gateway (about $2.2 and 50 minutes per 1,000 records).

```bash
scripts/run_enrichment.sh <cohort>                # from the repository root: run, checkpoint, live status

cd moros_pipeline/scripts
python3 load_enrichment.py --events ../output/enrichment_e3/<cohort>/<chunk>_events.csv   # dry run: no --confirm
python3 load_enrichment.py --events ... --limit 50 --confirm    # real, reversible trial
python3 load_enrichment.py --events ... --confirm
```

- **One events file per batch, always `--events-out`.** The `record_id` is the Mongo `_id`; a log
  from another identifier space must never be appended to.
- **Nothing is paid for twice.** Already-enriched documents are left out of the inputs, and `enrich`
  resumes from its own events file.
- **Truncated records are not retried automatically.** A record that hits the 16,000-token cap is
  recorded with `finish_reason: length`; retrying at the same cap truncates again. Raise
  `ENRICHMENT_MAX_TOKENS` first, then pass `--retry-truncated`.
- **The loader cleans and keeps history.** Closed-vocabulary values the parser flagged are cleaned
  by rule set `c2`, and an enrichment it replaces goes to `enrichment_history`.

The whole procedure, including building a cohort's inputs, is the
[`enrich` skill](../.claude/skills/enrich/SKILL.md) and
[`docs/enrichment_ebi.md`](../docs/enrichment_ebi.md). `export_journal_for_enrichment.py --journal
"<name as stored>" --max-usd <cap>` writes the same input columns straight from moros.

## The search space is a config file, not a constant

`config/search_space.yaml` holds the query. It used to be `AI_ML_QUERY` hardcoded in
`src/dome_triage/ingest/bulk_match.py`, so changing the corpus meant changing code.

Coverage is keyed on `sha256` of the canonical query, so **editing the terms invalidates coverage
for the changed query only** — the new query starts from nothing rather than inheriting the old
one's windows, while a cosmetic reordering changes nothing. `search_space_expansion/` has live
measured counts for candidate terms worth adding (BERT 38,074 · GPT 30,185 · U-Net 13,094 · …) and
the ones to avoid (`neural network` 1.55M, almost all biological).

Two authorities, deliberately not merged: the **ledger** knows what was *fetched* (including
windows that legitimately returned nothing); **moros** knows what was *loaded*. The ledger may be
ahead. moros being ahead means the ledger lost history, and the run stops — guessing there would
silently re-create the exact gap this pipeline exists to close.

## After any load — manual, and nothing does it for you

1. **Restart `observatory-ws`.** `FacetsService` is boot-loaded with **no TTL**, so new journals,
   MeSH terms and licences never appear until it restarts. `StatsService`, `CountService` and
   `JournalsService` are 24h TTL.
2. Re-run `python3 schema/generate_facet_stats.py --from-api <url>` in `../dome-ml-observatory` and
   check `/api/stats` reconciles.
3. Cut a schema release there with the `schema-version` skill if the shape changed. Never hand-edit
   a published `schema/releases/vX.Y.Z/` folder.
4. Recount the journal totals after a batch load (`fetch_journal_totals.py --check` says whether they
   are stale), then archive the corpus and build the release metadata
   ([`docs/release_metadata.md`](../docs/release_metadata.md)).
