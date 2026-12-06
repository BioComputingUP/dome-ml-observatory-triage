---
name: journal-totals
description: >
  Count each journal's whole Europe PMC output (every record, AI/ML or not; overall and per year) up
  to the corpus's own cutoff, read off the coverage ledger, and load it into the JournalTotals
  collection of dome_observatory, the denominator the Observatory's Journals page normalises AI/ML
  counts by. Trigger on "journal totals", "refresh the journal denominators", "normalise the journals
  page", and as the mandatory step of refresh-cycle right after a batch is loaded. Free (Europe PMC);
  writes only through load_journal_totals.py.
---

# journal-totals

The Journals page divides a journal's AI/ML papers by what it published. That is only meaningful if
both cover the **same window**, so the totals are counted to the corpus's own cutoff, which is read
off the coverage ledger and never typed:

- `FIRST_PDATE <= pdate_through`: the end of the latest fetched window;
- `FIRST_IDATE <= idate_through`: `CoverageLedger.indexed_through`.

Each refresh that loads a batch moves the cutoff, so the totals must be recounted after every batch
load. Until they are, `fetch_journal_totals.py --check` and `check_alignment.py --live` say STALE.

Schema v1.10.0 underpins it:

- every Content document carries `publication_metadata.journal_ids.key` (`nlm:<id>`, else `issn:` or
  `essn:`), and the totals are keyed on exactly that;
- the collection's shape is `mongo_landscape_export/scripts/journal_totals_schema.py`, published in
  the sibling as `journal-totals.schema.json`.

## Preconditions

- The batch is **loaded**. The fetch asks moros, which is the authority for what was loaded (AGENTS.md
  rule 6), and refuses while it holds less than 97% of what the latest window fetched.
- `journal_ids` are on the corpus. New batches carry them; the one-off backfill is described below.
- VPN for moros. Run in the `tools` container (`HOST_UID=$(id -u) HOST_GID=$(id -g) docker compose run
  --rm tools bash -c 'cd moros_pipeline/scripts && ...'`).

## Procedure

```bash
cd moros_pipeline/scripts

# 1. Say the cutoff and whether the live totals match it. Read-only, no Europe PMC calls.
python3 fetch_journal_totals.py --check

# 2. Smoke: 20 random journals. Prints calls/s; check one total by hand against Europe PMC.
python3 fetch_journal_totals.py --limit 20

# 3. Every journal with a positive: ~8,100 journals, free, about an hour. A journal of up to
#    10,000 records is paged and tallied (about 3 calls at the median); a larger one gets one count
#    per year bucket, in parallel. Measure calls/s on the
#    smoke and raise --max-workers until errors appear (default 48). Resumable: re-run the same
#    command after a failure, and only the missing journals are asked again.
python3 fetch_journal_totals.py
#    -> ../output/journal_totals_<pdate>_<idate>.jsonl (+ .keys.csv, .report.json)

# 4. Load: dry run, reversible trial, confirm. The loader refuses a partial file or one from an
#    earlier cutoff, and marks journals that dropped out as status "not_counted".
python3 load_journal_totals.py --input ../output/journal_totals_<pdate>_<idate>.jsonl
python3 load_journal_totals.py --input ... --limit 20 --confirm
python3 load_journal_totals.py --input ... --confirm

# 5. Verify.
python3 fetch_journal_totals.py --check          # "current"
python3 verify_corpus.py                         # JournalTotals invariants
python3 ../../schema/check_alignment.py --live
```

Then restart `observatory-ws` (sibling `deploy` skill). `JournalsService` reads the totals into
the same 24h cache as the journal table, so a restart is what makes the page show the new cutoff.

Undo with `python3 moros_write.py --rollback ../output/rollback/<run_id>.jsonl --confirm`. A
document the run created is reduced to a bare `{_id}` stub, which the API ignores. There is no
delete.

## The one-off journal_ids backfill (schema 1.10.0, before the first totals run)

```bash
python3 ../../scripts/export_corpus_keys.py                     # -> ../output/corpus_keys.csv
python3 fetch_epmc_metadata.py --input ../output/corpus_keys.csv \
    --output ../output/epmc_metadata_v1_10_0.csv --limit 3000   # smoke + rate
python3 fetch_epmc_metadata.py --input ../output/corpus_keys.csv \
    --output ../output/epmc_metadata_v1_10_0.csv
python3 join_journal_ids.py                                     # -> ../output/pid_journal_ids.csv
python3 migrate_v1_10_0.py            # dry run, then --confirm (after the sibling publishes v1.10.0)
python3 load_fields.py --mode journal_ids                       # then --limit 500 --confirm, --confirm
python3 verify_corpus.py
```

Always pass `--output ../output/epmc_metadata_v1_10_0.csv`. Pointed at the pre-1.10.0
`epmc_metadata.csv`, the metadata pass keeps appending in that file's own columns (so the routine
data-links refresh is unaffected), which means it drops the journal ids. `join_journal_ids.py` refuses
such a file.

## Report

- The cutoff.
- Journals counted, without an ISSN, and failed.
- Calls/s.
- Documents created and updated.
- `not_counted` journals.
- The run id and rollback path.
- From `verify_corpus`: how many journals hold more corpus documents than their Europe PMC total,
  with the worst few named.

## Do not

- Type a cutoff, or count a fetched batch that has not been loaded.
- Count a journal by title: Europe PMC's search has no NLM-id field, and a title search counts the
  wrong journal. A key with no ISSN stays `no_issn`.
- Load a file from an earlier cutoff over a newer one. The loader refuses it; don't work around that.
