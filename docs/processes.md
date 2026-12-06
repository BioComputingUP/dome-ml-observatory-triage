# The processes, step by step

What each step of the pipeline does, why, and the commands that run it. The
[README](../README.md) has the one-table overview; the agent skills in
[`SKILLS.md`](../SKILLS.md) run these same commands with their checks and confirmations.

**Where commands run.** Everything runs in Docker (`AGENTS.md` rules 8 and 9):

- `dome-triage ...` runs in the `pipeline` container, exactly as written below.
- Every `python3 ...` command runs in the `tools` container. Open a shell there once and run the
  commands as written:

  ```bash
  export HOST_UID=$(id -u) HOST_GID=$(id -g)
  docker compose run --rm tools bash
  ```

Nothing that costs money or writes to the database runs without `--confirm`; every write is a dry
run first, then a `--limit` trial, then the full write.


## The pipeline at a glance, script by script

```
Europe PMC ──fetch_search_space.py──▶ windows never fetched ──build_incoming_documents.py──▶ staged CSV
                                                                    (records moros has never seen)
                        │
                        ▼
      dome-triage llm-classify classify --scope staged_file        (DeepSeek V4.1 Flash, prompt v1)
                        │  classification events (positive / negative / undeterminable + rationale)
                        ▼
      fetch_citations.py --with-licence ──▶ citation counts + licences for the batch
                        │
                        ▼
      fetch_annotations.py · fetch_datalinks.py · fetch_ebisearch_*.py · build_data_links.py ──▶ data links for the batch
                        │
                        ▼
      build_staged_documents.py ──▶ documents JSONL (the authored schema version) ──load_documents.py──▶ moros
                                                                  ensure_indexes.py · verify_corpus.py

positives already in moros ──export_journal_for_enrichment.py──▶ enrich (prompt e3, GLM-5.3-Flash on the EMBL-EBI gateway) ──load_enrichment.py──▶ moros
moros ──fetch_citations.py --max-age-days N──▶ join_citations.py ──load_fields.py --mode citations──▶ moros
moros ──fetch_fulltext.py──▶ load_fields.py --mode fulltext──▶ moros          (Europe PMC inEPMC / inPMC, after embargoes lift)
moros ──scripts/zenodo_archive.py──▶ Zenodo: a new version of 10.5281/zenodo.22259905 (records + journal totals + sidecar + schemas + vocabularies)
moros ──export_corpus_keys.py──▶ fetch_epmc_metadata.py ──▶ fetch_annotations.py · fetch_datalinks.py · fetch_ebisearch_*.py ──▶ build_data_links.py ──load_fields.py --mode preprints | data_links | identifiers──▶ moros
moros ──fetch_journal_totals.py──▶ load_journal_totals.py──▶ moros (JournalTotals)       (after every batch load)
```

## 1. Triage — fetch new records and keep only the unseen ones

**What is fetched.** The search space is a config file, `moros_pipeline/config/search_space.yaml`:
`"artificial intelligence" OR "machine learning"`, every Europe PMC source (MED, PMC, PPR
preprints, AGR, PAT), windowed by first publication date from 1900. Each record comes back with
pmid / pmcid / doi, title, abstract, authors, journal, year, MeSH headings, publication types,
author keywords and the open-access flag. Licence strings and citation counts are fetched in a
separate keyed pass (step 3), because the cheap `lite` result type carries no licence.

**What "new" means.** `moros_pipeline/output/coverage_ledger.json` records every (query, year
window) ever fetched; coverage is keyed on the sha256 of the canonical query, so editing the terms
starts fresh coverage for the new query only. `build_incoming_documents.py` mints each record's
deterministic UUID5 (`mongo_landscape_export/scripts/pid.py`, `pmcid > doi > pmid`) and drops
every `_id` already in moros. The same paper always mints the same `_id`, whichever path it
arrives by, which is what makes every later load idempotent.

```bash
cd moros_pipeline/scripts
python3 fetch_search_space.py --show-query          # the exact query and its hash, no fetch
python3 fetch_search_space.py --dry-run             # which windows are missing
python3 fetch_search_space.py --up-to today         # fetch them (the current year is always re-fetched)
python3 build_incoming_documents.py --incoming ../output/incoming/<query-hash>
#   -> ../output/incoming_new.csv   (pid, pmid, pmcid, doi, title, abstract, journal, year, ...)
```

Free: Europe PMC charges nothing. The run stops, rather than guessing, if moros holds documents in
years the ledger has never recorded.

## 2. Classification — is this an AI/ML methods paper?

DeepSeek V4.1 Flash acts as an independent second curator (the pipeline calls the legacy id
`deepseek-v4-flash`, which DeepSeek has routed to V4.1 Flash since 2026-09-10). The system message
is the preamble plus the **full text of `curation_criteria/CRITERIA.md`** (prompt `v1`); the user
message is exactly `title / journal / year / abstract` and nothing else, so no label, MeSH term or
prior decision can reach the model. The answer is `positive`, `negative` or `undeterminable` with
a two-sentence rationale. Validated against human curation at kappa 0.81 before it was ever run at
scale. Every event records the criteria sha256 it was judged under; resumption keys on it, so a
criteria edit starts a fresh, non-conflated batch.

```bash
# Cost first (see COST_DASHBOARD.md; ~$0.0002 per record billed), then run:
docker compose run --rm pipeline dome-triage llm-classify classify \
    --scope staged_file --input /app/moros_pipeline/output/incoming_new.csv \
    --tier flash --concurrency 400 --estimated-usd <X> --confirm
#   -> moros_pipeline/output/incoming_new_classification_events.csv
```

Resumable (already-classified records are never re-paid for), crash-safe (each event streams to
disk), and locked (a second run on the same events file exits naming the holder).

## 3. Build documents and load them

Citations and licences are fetched for the batch by three keys (`pmid -> doi -> pmcid`). The
staged CSV already carries each record's Europe PMC identity, preprint server and data-links
summary, read off the search response at no extra cost; the data links themselves are fetched for
the batch and merged (Europe PMC for every record, EBI Search for the positives). Then the staged CSV and its events become documents through the same
`schema.build_document()` every record in the corpus was built with.

```bash
cd moros_pipeline/scripts
#    Into a batch file: the shared epmc_citations.csv predates the licence columns, so licences
#    appended there are invisible to the builder (2026-09-15).
python3 fetch_citations.py --with-licence --input ../output/incoming_new.csv \
    --output ../output/incoming_new_citations.csv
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
python3 ../../mongo_landscape_export/scripts/build_staged_documents.py \
    --staged ../output/incoming_new.csv \
    --events ../output/incoming_new_classification_events.csv \
    --citations ../output/incoming_new_citations.csv --licence-fetch ../output/incoming_new_citations.csv \
    --data-links ../output/incoming_new_pid_data_links.csv \
    --identifiers ../output/incoming_new_pid_identifiers.csv
#   -> ../../mongo_landscape_export/output/incoming_new_documents.jsonl

python3 load_documents.py --input ../../mongo_landscape_export/output/incoming_new_documents.jsonl   # dry run: no --confirm
python3 load_documents.py --input ... --limit 100 --confirm     # real, reversible trial
python3 load_documents.py --input ... --confirm
python3 ensure_indexes.py && python3 verify_corpus.py --expect-count <previous + loaded>
```

Records with no abstract, and parse errors, are left out and counted rather than guessed at.

**After any load, by hand:** restart `observatory-ws` (its facet cache is boot-loaded with no
TTL, so new journals, MeSH terms and licences are invisible until then), and if the document
shape or a vocabulary changed, follow the release procedure in [`schema/README.md`](../schema/README.md).

## 4. Enrichment — model details for the positives

A separate, deliberate cycle, run per cohort (a set of journals, or the positives a refresh just
loaded). The production prompt is **`e3`**, on GLM-5.3-Flash served by the EMBL-EBI gateway, since
2026-11-16; every enriched record in the corpus is on it. The system message carries the vocabularies
in `curation_criteria/e3/` verbatim: EDAM domain in three tiers, learning paradigm, model family and
model use (closed), and canonical model-type spellings (open: an unlisted method is tagged verbatim).
It never asks the positive/negative question, so it cannot revise a verdict, and the database
writer's allowlist makes that structural.

```bash
scripts/run_enrichment.sh <cohort>      # a tmux session: the run, a 15-minute checkpoint, live status
```

- **Cost and speed:** about $2.2 and 50 minutes per 1,000 records, counted against the gateway key's
  budget. The gateway caps throughput at about 20 records a minute whatever the concurrency, and is
  reachable only from the EBI network or VPN.
- **Inputs** are 5,000-record chunks in the private runs repository, checked against `SHA256SUMS`
  before a run starts; the events are pushed back there every 15 minutes.
- **Loading** is `load_enrichment.py` (dry run, `--limit 50 --confirm`, `--confirm`). It cleans
  closed-vocabulary values deterministically (rule set `c2`) and keeps any enrichment it supersedes
  in `enrichment_history`.
- **Truncated records** (the 16,000-token cap) are recorded, not retried blindly: retrying at the
  same cap truncates again. Raise `ENRICHMENT_MAX_TOKENS` first, then `--retry-truncated`.

The full procedure is the [`enrich` skill](../.claude/skills/enrich/SKILL.md); the gateway's
configuration, the quality check and the measured concurrency are in
[`enrichment_ebi.md`](enrichment_ebi.md). The earlier prompts (`e1` on DeepSeek, `e2` on Z.ai) are
kept only to reproduce earlier work; what was measured about them is in
[`moros_pipeline_measurements.md`](moros_pipeline_measurements.md) and
[`enrichment_e2_glm53.md`](enrichment_e2_glm53.md).

## 5. Citation refresh — keep `citation_count` current on existing records

Counts are stored with a fetch timestamp, so a refresh only re-fetches entries older than a chosen
age and writes three fields through the `citations` allowlist, which cannot reach anything else.

```bash
cd moros_pipeline/scripts
python3 fetch_citations.py --max-age-days 30                  # only stale keys; lite result type
python3 join_citations.py --corpus-from-moros                 # -> ../output/pid_citations.csv
python3 load_fields.py --mode citations --input ../output/pid_citations.csv            # dry run
python3 load_fields.py --mode citations --input ../output/pid_citations.csv --limit 500 --confirm
python3 load_fields.py --mode citations --input ../output/pid_citations.csv --confirm
```

## 6. Europe PMC identity, preprint servers and data links

Schema v1.3.0 gives every document its Europe PMC identity (`source.epmc_source`,
`identifiers.epmc_id`) and, for a preprint, its server (`publication_metadata.preprint_server`);
v1.4.0 adds the `data_links` group: the datasets, accessions, data citations and supplementary
files Europe PMC links to the paper. New records arrive with both. For the existing corpus, one
free, retrospective pass, built to saturate the APIs rather than trickle:

```bash
cd moros_pipeline/scripts
python3 ../../scripts/export_corpus_keys.py
python3 fetch_epmc_metadata.py --limit 3000      # sample: prints calls/s and error rate
python3 fetch_epmc_metadata.py                   # identity + summary, batched core search, ~3,400 calls
python3 fetch_annotations.py --limit 3000
python3 fetch_annotations.py --max-workers 128   # text-mined accessions, 8 ids per call
python3 fetch_datalinks.py                       # Scholix residual: cross-references, data citations
python3 fetch_ebisearch_domains.py               # EBI Search: accepted domains, dumped whole
python3 fetch_ebisearch_xrefs.py discover --max-workers 256   # EBI Search: which domains name each positive
python3 fetch_ebisearch_xrefs.py detail          # EBI Search: the entries, for domains too large to dump
python3 build_data_links.py --report-only        # coverage, resource mix, unmapped names, rejected domains
python3 build_data_links.py                      # -> pid_preprints.csv, pid_data_links.csv, pid_identifiers.csv
python3 migrate_v1_4_0.py                        # once: dry run, then --confirm
python3 migrate_v1_5_0.py                        # once, after it: dry run, then --confirm
python3 load_fields.py --mode preprints          # dry run -> --limit 500 --confirm -> --confirm
python3 load_fields.py --mode data_links         # same
python3 load_fields.py --mode identifiers        # same
```

Schema v1.5.0 adds, for positives only, the links EBI Search's databases hold for the paper:
deposits in ENA, GEO, PRIDE, PDBe and two dozen more repositories, the paper's bio.tools record,
and its DOME Registry report, which also fills `identifiers.dome_registry`. They merge into the
same `data_links` block with no duplicate link, and each link records the route that found it.
[`docs/data_links_sources.md`](data_links_sources.md) lists every accepted and refused
source.

The Europe PMC routes, the resource catalogue and the throughput rules are in
[`moros_pipeline_measurements.md`](moros_pipeline_measurements.md); the preprint rules (PPR-first, never
`pick_best()`) in [`docs/preprint.md`](preprint.md).

## 7. Cross-links

`identifiers.dome_registry` is filled from schema v1.5.0 by the data-links build, from the DOME
Registry's EBI Search entries, for positives. `bioai_repo`, `huggingface`, `kaggle` and `zenodo`
exist on every document and are null. [`cross_links/`](../cross_links/README.md) holds the plan for
filling them, largely by deriving them from `data_links` (a Zenodo DOI, a repository link) plus
the repository APIs Europe PMC does not cover. Nothing there writes yet; the `identifiers` write
mode they will load through exists.

## 7b. Journal totals — the denominator for the Journals page

Schema v1.10.0 stores each record's journal identifiers (`publication_metadata.journal_ids`: NLM
id, ISSN, eISSN and the grouping `key`). The `JournalTotals` collection holds each journal's whole
Europe PMC output, overall and per year, counted up to the corpus's own cutoff, which is read off
the coverage ledger. That lets the Observatory show what share of a journal's output is AI/ML, not
just how many AI/ML papers it has. `fetch_journal_totals.py` counts it (free, about an hour) and
`load_journal_totals.py` loads it. Recount after every batch load: the `journal-totals` skill, step
4b of `refresh-cycle`.

## 8. Release metadata — the corpus in DCAT and schema.org

Each corpus release is described once, in DCAT 3 and schema.org, from facts only this repository
has at release time: the verified counts, the schema version, the criteria and vocabulary hashes,
the search-space hash and the pipeline commit. The sibling serves it at `/api/catalog`; the
per-record metadata (JSON-LD, Signposting, OAI-PMH, sitemaps) is projected there from each document.
Schema v1.6.0 adds the datestamp that needs: `record_modified`, which OAI-PMH harvests by
(`from` / `until`) and the sitemap reports as `lastmod`, moved only by a write that changes a
harvested value.

```bash
cd moros_pipeline/scripts
python3 verify_corpus.py
python3 ../../scripts/zenodo_archive.py --check                                   # is this corpus archived yet?
python3 build_release_metadata.py --zenodo-doi 10.5281/zenodo.<version>           # dry run
python3 build_release_metadata.py --zenodo-doi 10.5281/zenodo.<version> --write   # -> ../dome-ml-observatory/metadata/releases/<YYYY-MM>/
```

The corpus is archived first (`scripts/zenodo_archive.py`: the records, the journal totals, the
schemas and the vocabularies, as a new version of
[10.5281/zenodo.22259905](https://doi.org/10.5281/zenodo.22259905)), so the release can name that
version's DOI.

What the file says and what it refuses: [`docs/release_metadata.md`](release_metadata.md).
