---
name: moros-write
description: >
  The only way anything is written to moros (dome_observatory.Content, and its JournalTotals
  collection): loading a classified batch
  as new documents, merging an enrichment events file, refreshing citation, licence or full-text fields,
  rolling a write back, and checking or creating the indexes. Trigger on "load the batch",
  "load to moros", "merge the enrichment", "roll back run X", "check the indexes", "verify the
  corpus", or any request that changes the database. Dry run first, reversible trial second,
  confirm third, verify last, restart observatory-ws after.
---

# moros-write

Host Python from `moros_pipeline/scripts/`, on the VPN, with `moros_pipeline/.env`. Every writer
here is dry-run by default, restricted to an allowlist of leaf field paths per mode
(`moros_write.py::WRITE_MODES`), and snapshots the prior values of exactly the paths about to change
to `../output/rollback/<run_id>.jsonl` before the first batch. There is no drop, delete or
whole-document replace path. **Never drop `Content`**: it destroys `positives_text`, and search
silently degrades to a regex scan with no error anywhere.

Always, in this order: a dry run (the command without `--confirm`; no loader has a `--dry-run`
flag) → `--limit N --confirm` (a real, reversible trial) → `--confirm` → `verify_corpus.py` → the post-load checklist. Report the run id and the
rollback path after every confirmed write.

## A. Load a classified batch as new documents

```bash
cd moros_pipeline/scripts
# 1. Citations AND licences for the batch, by pmid -> doi -> pmcid. --with-licence is required for
#    new records (the lite result type carries no licence).
#    Into a batch file: the shared epmc_citations.csv predates the licence columns, so licences
#    appended there are invisible to the builder (2026-09-15).
python3 fetch_citations.py --with-licence --input ../output/incoming_new.csv \
    --output ../output/incoming_new_citations.csv

# 1b. Data links for the batch. The staged CSV already carries epmc_source / epmc_id, the preprint
#     server and the data-links summary; only the link fetches and the merge remain. Europe PMC for
#     every record; EBI Search for the batch's positives (schema v1.5.0), which needs the events.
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
#     (/datalinks down, or fetch_datalinks.py found no targets and wrote no file? add
#      --datalinks-scope none; the next data-links refresh completes them)

# 2. Documents, through the same schema.build_document() every record was built with.
python3 ../../mongo_landscape_export/scripts/build_staged_documents.py \
    --staged ../output/incoming_new.csv \
    --events ../output/incoming_new_classification_events.csv \
    --citations ../output/incoming_new_citations.csv --licence-fetch ../output/incoming_new_citations.csv \
    --data-links ../output/incoming_new_pid_data_links.csv \
    --identifiers ../output/incoming_new_pid_identifiers.csv --report-only
python3 ../../mongo_landscape_export/scripts/build_staged_documents.py \
    --staged ../output/incoming_new.csv \
    --events ../output/incoming_new_classification_events.csv \
    --citations ../output/incoming_new_citations.csv --licence-fetch ../output/incoming_new_citations.csv \
    --data-links ../output/incoming_new_pid_data_links.csv \
    --identifiers ../output/incoming_new_pid_identifiers.csv
#    -> ../../mongo_landscape_export/output/incoming_new_documents.jsonl + .report.json

# 3. Load. Pre-flight splits inserts from updates; for a new batch expect "all new".
python3 load_documents.py --input ../../mongo_landscape_export/output/incoming_new_documents.jsonl
python3 load_documents.py --input ... --limit 100 --confirm
python3 load_documents.py --input ... --confirm

# 4. Indexes and invariants.
python3 ensure_indexes.py                      # report; --confirm only if one is missing
python3 verify_corpus.py --expect-count <baseline + documents loaded>
```

Report: built / left out (no abstract, parse errors) / inserted / already existing / errors, the
new count, and whether every invariant passed. `load_documents.py` refuses to replace an existing
document whose content differs; do not pass `--allow-replace-existing` unless the user has decided
the existing document should lose what the new one lacks.

## B. Merge enrichment events files

Events come from wherever the model ran (this laptop, or the EBI laptop through the private runs
repository `../dome-ml-observatory-enrichment-runs`, pulled and checked with `sha256sum -c SHA256SUMS`).
Ingestion is the same either way, and everything it decides is in scripts, not in this skill:

```bash
# 0. Read-only audit of what ingestion will do, and the vocabulary-gap list (no database):
python3 enrichment_clean.py --events <runs>/events/<cohort>/*_events.csv --gaps-md ../../docs/enrichment_vocab_gaps.md
# 1. The corpus must be at schema 1.8.0 or later (the loader refuses below it; it has been since
#    2026-11-20). A corpus restored from before then needs migrate_v1_7_0.py and migrate_v1_8_0.py,
#    each a dry run then --confirm, after the release is published and check_alignment.py says aligned.
# 2. Load: one run per file, several files per command.
python3 load_enrichment.py --events <files...>                       # dry run
python3 load_enrichment.py --events <first file> --limit 50 --confirm
python3 load_enrichment.py --events <files...> --confirm
# 3. If verify_corpus.py reports off-vocabulary values on documents loaded before cleaning existed:
python3 load_enrichment.py --clean-existing                          # dry run, then --confirm
```

What the loader does to every event, deterministically:
- **Cleaning `c2`** (`enrichment_clean.py`, the default; `--ruleset c1` reproduces the 2026-11-20 rules):
  closed-vocabulary values the parser flagged but kept are mapped to their label through the reviewed
  alias map `curation_criteria/cleaning/c2_aliases.json`, moved to their right field, trimmed to the cap
  or dropped. Each change is appended to `llm_enrichment.vocab_violations` as `cleaned:c2:...` and listed
  in `../output/<run_id>.cleaning.csv`. Extending the alias map is a new rule set (c3): see the file's
  `acceptance` block for what qualifies.
  The events file is never edited.
- **History**: a document that already holds an enrichment from another prompt or batch keeps it in
  `enrichment_history` (oldest first) before the new values are set. The dry run reports how many
  documents a load would supersede; say that number to the user before confirming. Re-loading the
  same batch adds nothing.

The `enrichment` allowlist covers `content_filters`' seven vocabulary fields, the `llm_enrichment`
group and `enrichment_history` only; it cannot reach `llm_classification`. `parse_error` rows are
skipped. Never merge an events file written for a comparison (`enrichment_revalidation_*`).
From the dry run report per file: ok / parse_error, ids not found (must be 0), cleaned documents,
superseded documents. After `--confirm`: matched / modified and the enriched count; then
`verify_corpus.py`, which fails on any off-vocabulary closed value or malformed history.

## C. Field refreshes

```bash
python3 load_fields.py --mode citations --input ../output/pid_citations.csv            # dry run
python3 load_fields.py --mode citations --input ../output/pid_citations.csv --limit 500 --confirm
python3 load_fields.py --mode citations --input ../output/pid_citations.csv --confirm
python3 load_fields.py --mode licences  --input ../output/pid_licences.csv  ...         # same shape
```

`citations` cannot reach `decision_provenance`; `licences` writes `license` and `open_access`
only. A licence key EPMC cannot answer is written as `""` (looked up, none disclosed), never left
`null` (never looked up).

```bash
python3 load_fields.py --mode preprints  --input ../output/pid_preprints.csv   ...      # same shape
python3 load_fields.py --mode data_links --input ../output/pid_data_links.csv  ...      # same shape
python3 load_fields.py --mode identifiers --input ../output/pid_identifiers.csv ...     # same shape
python3 load_fields.py --mode journal_ids --input ../output/pid_journal_ids.csv ...     # same shape (v1.10.0)
```

`journal_ids` writes the five `publication_metadata.journal_ids` leaves only (the key through
`schema.journal_ids`, the one rule), never the journal title. The file comes from
`join_journal_ids.py` off a v1.10.0 metadata pass (the `journal-totals` skill gives the one-off
backfill). It does not stamp `record_modified`: no metadata projection carries a journal id yet.

```bash
python3 fetch_fulltext.py                                                               # read-only
python3 load_fields.py --mode fulltext   ...                                            # same shape
```

`fulltext` writes `source.access.fulltext_available` only, from Europe PMC's `inEPMC` / `inPMC` (the
bulk match's rule). `fetch_fulltext.py` targets the `false` values that go stale -- any document
with a PMCID (a PMC embargo lifts after the fetch) and every curated-merge document (never looked
up) -- and the dry run reports how many flags would change before anything is written. It does not
stamp `record_modified`: the flag is in neither the Dublin Core nor the JSON-LD.

`preprints` writes `identifiers.epmc_id`, `source.epmc_source` and, only when Europe PMC gave one,
`publication_metadata.preprint_server`. `data_links` writes the `data_links.*` leaves only; it
cannot reach `identifiers.*`. `identifiers` writes `identifiers.dome_registry` (the DOME Registry
entry, or `""` for a positive looked up with none); its allowlist is the five reserved identifier
leaves and `schema_version`, so it cannot reach `data_links.*`, the Europe PMC identity or any
verdict. All three files come from `build_data_links.py` (the `data-links` skill).
`load_fields.py --mode data_links` and `load_documents.py` refuse, before connecting, any input
whose link ids or URLs fail `link_identifiers.malformed_links()` ("refusing to load ... malformed
data link"). That means the staging file is stale or was edited: rebuild it with
`build_data_links.py`; never strip the offending rows by hand.

## D. Remove a paper that was loaded twice

```bash
python3 resolve_duplicates.py                                   # classify every group, write the report
python3 resolve_duplicates.py --limit 50 --confirm              # a real, restorable 50-group trial
python3 resolve_duplicates.py --confirm
python3 resolve_duplicates.py --restore ../output/rollback/<run_id>.deleted.jsonl --confirm
```

The `_id` is UUID5 of the first of pmcid > doi > pmid, so a paper fetched before and after Europe PMC
gave it a PMCID mints two ids. This keeps the copy minted from the group's identifiers combined, the
id the next fetch will mint, and refuses a group that is not one paper twice: two Europe PMC records
sharing a DOI, a curated or registry record, or a copy carrying an enrichment, a DOME entry, an
abstract or data links the keeper lacks. A disclosed licence or a higher citation count moves to the
keeper first through the `licences` and `citations` modes above. Every removed document is written
whole to `../output/rollback/<run_id>.deleted.jsonl` before the first delete; `--restore` puts them
back. `verify_corpus.py` fails while a removable duplicate is in the corpus, so run it after.

## E. Roll back

```bash
python3 moros_write.py --rollback ../output/rollback/<run_id>.jsonl --confirm      # any field write
python3 load_documents.py --reverse ../output/rollback/<run_id>.inserted.json --confirm   # deletes only ids that run inserted
```

Restores absent-vs-null faithfully. Run `verify_corpus.py` afterwards.

## F. Indexes

`python3 ensure_indexes.py` reports; `--confirm` creates a missing `class_year_id` (~4 s),
`positives_text` (~3 min, ~1 GB of transient sort files) or `record_modified_positive` (schema
v1.6.0: partial on positives, the keyset OAI-PMH and the sitemaps page by). `--measure-citation-sort` says whether a
citation index is warranted yet. Do not create indexes speculatively on a shared production host.

## G. Shape migrations

```bash
python3 migrate_v1_4_0.py            # pre-flight: refuses any schema_version it does not expect
python3 migrate_v1_4_0.py --confirm  # one updateMany: 1.2.0 -> 1.4.0, new fields at never-looked-up values
python3 migrate_v1_4_0.py --reverse --confirm   # only before any preprints / data_links load
```

Every migration runs only after `check_alignment.py` shows its release published, and before any
field load of that release (`schema/README.md`, "Release procedure"). Rollback is a constant inverse, not a
snapshot, and `--reverse` refuses once real data has landed.

```bash
python3 migrate_v1_5_0.py            # 1.4.0 -> 1.5.0: the version stamp only
python3 migrate_v1_5_0.py --confirm
python3 migrate_v1_5_0.py --reverse --confirm   # only before any v1.5.0 data_links / identifiers load
```

v1.5.0 adds keys inside the `data_links` arrays and fills `identifiers.dome_registry`; both arrive
through `load_fields.py`, so migrate first. `verify_corpus.py` fails on a document carrying v1.5.0
link keys under an older version, and `--reverse` refuses once EBI Search links or a DOME Registry
id have landed.

```bash
python3 migrate_v1_5_1.py            # 1.5.0 -> 1.5.1: the version stamp only
python3 migrate_v1_5_1.py --confirm
python3 migrate_v1_5_1.py --reverse --confirm   # always safe: v1.5.1 puts nothing in documents
```

v1.5.1 changes no field: the two modelling vocabularies gained `ontology_mappings`.

```bash
python3 migrate_v1_6_0.py                        # 1.5.1 -> 1.6.0: the version, plus one record_modified stamp on every document
python3 migrate_v1_6_0.py --confirm
python3 ensure_indexes.py --confirm              # then build record_modified_positive
python3 migrate_v1_6_0.py --reverse --confirm    # always safe: sets 1.5.1 back and removes record_modified
```

v1.6.0 adds `record_modified`, the datestamp OAI-PMH harvests by. From then on `SafeWriter` stamps it
itself in the `enrichment`, `licences`, `preprints`, `data_links` and `identifiers` modes, only on
documents whose values actually change, and `load_documents.py` on every document it writes. The
`citations` refresh never stamps, so a count refresh never forces a re-harvest.

```bash
python3 migrate_v1_10_0.py                       # 1.9.2 -> 1.10.0: the version, every journal_ids leaf null
python3 migrate_v1_10_0.py --confirm
python3 migrate_v1_10_0.py --reverse --confirm   # only before the journal_ids load
```

v1.10.0 adds `publication_metadata.journal_ids` and the JournalTotals collection. Run the migration,
then `load_fields.py --mode journal_ids`, then section H.

## H. Journal totals (the JournalTotals collection, v1.10.0)

```bash
python3 fetch_journal_totals.py --check                                         # read-only
python3 load_journal_totals.py --input ../output/journal_totals_<pdate>_<idate>.jsonl   # dry run
python3 load_journal_totals.py --input ... --limit 20 --confirm
python3 load_journal_totals.py --input ... --confirm
```

The third write path. Mode `journal_totals` is bound to the JournalTotals collection, and no other
mode can reach it. It is the only mode that may create a document (upsert); a created document rolls
back to a bare `{_id}` stub. The loader refuses a file from an earlier cutoff or a partial one, and
rewrites journals missing from the file as `status: "not_counted"`, so the collection holds one
cutoff. The `journal-totals` skill runs the fetch before this.

## After any confirmed write: the manual checklist

1. Ask, then bring production up to date: the sibling's `deploy` skill (it reads the production Docker
   context from its gitignored `production-context.local.md`). A data-only load needs a restart of
   `observatory-ws` (its facet cache is boot-loaded with no TTL); a load that came with a schema
   release or app changes needs a **deploy** of the pushed, CI-built images. **The load is not
   finished until `https://observatory.dome-ml.org/api/stats` shows it** (`corpus.enriched`, the
   count, `schema_version`): on 2026-11-20 moros held 103,605 enriched records while production
   still served a four-week-old build showing 3,532. Restart the local stack too if it is running
   (`docker compose -f docker-compose-local.yml up -d --build observatory-ws observatory-ui`).
2. In `dome-ml-observatory`: `python3 schema/generate_facet_stats.py --from-api <url>` and check
   `/api/stats` reconciles with `verify_corpus.py`. Refresh every displayed figure
   `grep -rn corpus-figures` finds there from that `/api/stats`.
3. If `SCHEMA_VERSION` or a vocabulary changed: `schema-sync` here, then their `schema-version`
   skill. If `prompts/PROMPT_HASHES.json` changed: add the new criteria or prompt pin there
   (`core/curation-criteria.ts` and `observatory-ws/src/metadata/metadata-urls.ts`, together).
4. Archive: `python3 ../../scripts/zenodo_archive.py --check`, then `--no-publish`, and publish the
   draft with `--publish-draft <id>` once the user says so (`refresh-cycle` step 8). Then the release
   metadata, which names that version: `build_release_metadata.py --zenodo-doi <version DOI> --write`.
5. Keep the events file until this checklist is done; it is the paid record of the run.
