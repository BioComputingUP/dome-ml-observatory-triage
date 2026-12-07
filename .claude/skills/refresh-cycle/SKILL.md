---
name: refresh-cycle
description: >
  Run the whole recurring refresh in order with a check-in before every paid or writing step:
  triage-fetch → (ask) classify → (ask) moros-write load → (ask) journal-totals → (ask) enrich →
  moros-write merge →
  optional citations-refresh, the full-text refresh, then the post-load checklist, the Zenodo
  archive and processing-log. Trigger on "do the
  refresh", "run the whole pipeline", "bring the corpus up to date", or a pasted
  BULK_UPDATE block. Never runs a paid or writing step without the user's explicit yes at that step.
---

# refresh-cycle

Each step is its own skill and is independently resumable; this skill only sequences them and
holds the check-ins. Read `SKILLS.md` for the map. Preconditions: VPN, `moros_pipeline/.env`, both
Docker images built, `docker ps` shows no `pipeline` container, and in the root `.env` the key each
step you will run needs: `DEEPSEEK_API_KEY` (step 3), `EBI_LLM_*` and the EBI network or VPN (step
5), `ZENODO_TOKEN` (step 8). Step 5 also needs a checkout of the private runs repository beside this
one and `gh` logged in to an account that can push to it. Every `python3` command runs in the
`tools` container (`docker compose run --rm tools ...`).

## Parameters

A run is usually started from the block in `BULK_UPDATE.md`, pasted with its values filled in.
Restate the values back in one short table before step 1; anything left out takes the default the
template shows. Parameters choose which steps run and how far. **They never remove a check-in**:
every paid or writing step still stops for a yes.

| Parameter | What it controls |
|---|---|
| `coverage_up_to` | `--up-to` for the fetch dry run and the fetch, which normally runs as `--indexed-since last` (everything first indexed since the last fetch). "N weeks" or "N months" means N after the last cutoff: `coverage_ledger.indexed_through`. Say the date you computed. |
| `classify` | `no` stops after step 2; the batch stays staged. |
| `classify_smoke_limit` | the `--limit` of the smoke run in step 3. |
| `load_to_moros` | `no` stops after step 3; the events file is kept. Every verdict loads: an unloaded record comes back as new and is paid for again. |
| `data_links_for_batch` | `no` passes `--datalinks-scope none` and skips the EBI Search fetches in step 4; the next data-links refresh completes them. |
| `enrich` | `no`, `batch_positives` (this run's classification batch, `--batch-id`) or `journal:"<exact name>"`. |
| `enrich_max_records` | the export's `--limit`. |
| `enrich_max_usd` | the export's `--max-usd`. |
| `journal_totals` | `yes` (default) runs step 4b; `no` skips it and records the totals as stale under "Left undone". |
| `citations_refresh` | `yes` runs `citations-refresh` in step 6. |
| `fulltext_refresh` | `yes` runs the full-text refresh in step 6. |
| `data_links_refresh` | `when_due` runs it only past its age thresholds; `yes` or `no` decides. |
| `archive_to_zenodo` | `yes` runs the Zenodo archive in step 8. |
| `wait_for_off_peak` | `yes`: a paid step that would cross a peak window waits for the earliest fully off-peak start and says so. `no`: state the peak cost and ask. |
| `update_processing_page` | `yes` runs `processing-log` in step 9. |
| `deploy_page` | `yes` is the user's request to deploy the page after its commit. Default `no`. |
| `notes` | followed where they do not remove a check-in. |

## Steps

1. **Baseline.** `python3 moros_pipeline/scripts/verify_corpus.py` (note the count),
   `python3 schema/check_alignment.py --live`, `python3 scripts/check_no_absolute_paths.py` and
   `python3 prompts/render_prompts.py --check`. Drift is a stop unless the user accepts it.
   `fetch_journal_totals.py --check` should say `current`; if it says STALE, the previous round
   skipped step 4b. Say so: step 4b of this round will correct it.
2. **`triage-fetch`** with `--indexed-since last --up-to <coverage_up_to>` (year windows only for a
   year never fetched). Report the window, records returned, how many are new, how many are already in
   the corpus under an older `_id`, and how many have no abstract.
   → **Ask:** classify N records for ~$X (`cost-estimate`: live prices, the model that answers,
   balance, dashboard regenerated, off-peak status)?
3. **`classify`.** Read the balance. Smoke `--limit <classify_smoke_limit>`, then the batch. Poll the
   balance until the charge settles (it lags by minutes) and log the delta. Report counts and the
   billed cost.
   → **Ask:** build documents and load into moros?
4. **`moros-write` A.** Citations + licences into the batch's own file, and data links for the batch
   (Europe PMC for every record, EBI Search for the positives), build, dry run, `--limit 100` trial, confirm,
   `ensure_indexes.py`, `verify_corpus.py --expect-count`. Report inserted / left out, how many new
   documents carry data links, and how many carry a DOME Registry entry.
   → **Ask:** recount the journal totals at the new cutoff (free, about an hour, writes the
   JournalTotals collection)?
4b. **`journal-totals`. Mandatory once a batch is loaded**: the load moved the cutoff, and the
   Journals page divides AI/ML counts by totals that must cover the same window. `--check` (it now says
   STALE), a smoke `--limit 20`, the full fetch, then the load: dry run, `--limit 20 --confirm`,
   `--confirm`. Then `--check` says `current`. Report the cutoff, the journals counted, the calls/s and
   the run id. If the user declines, say that the Journals page will show the previous cutoff's
   totals until it runs, and record it under "Left undone".
   → **Ask:** enrich now with the latest prompt (e3) on the EBI gateway (the `enrich` cohort, capped at
   `enrich_max_records`; N records, about N / 20 minutes and $2.2 per 1,000 of the key's budget; needs the
   EBI network or VPN)? A different cohort? Not this time?
5. **`enrich`** (if yes), following the `enrich` skill. `scripts/run_enrichment.sh <cohort>` reads its
   inputs only from the runs repository's `inputs/<cohort>/` and refuses any file `SHA256SUMS` does not
   list, so the batch goes there first: name the cohort (for example `refresh_<YYYYMMDD>`), export with
   `export_journal_for_enrichment.py --batch-id <classification batch id> --limit <enrich_max_records>
   --max-usd 0 --out ../../../dome-ml-observatory-enrichment-runs/inputs/<cohort>/enrich_input_<cohort>_c01.csv`
   (one file of at most 5,000 records per chunk, names ending `_cNN`), then rewrite the manifest and
   push with `scripts/runs_repo.py`'s `write_sha256sums` and `commit_and_push` (they need
   `GH_TOKEN=$(gh auth token)` and refuse a repository GitHub does not confirm private). Run it with
   `scripts/run_enrichment.sh <cohort>` (watched tmux session, live ETA), then **`moros-write` B** to merge: the read-only audit and gap list, dry run,
   `--limit 50 --confirm`, `--confirm`. Report ok / truncated / cleaned / superseded and the wall time.
6. **`citations-refresh`** if `citations_refresh` is yes (free); the **full-text refresh** if
   `fulltext_refresh` is yes (free, under a minute): `fetch_fulltext.py`, then `moros-write` C's
   `fulltext` mode -- dry run (it reports how many flags would change; any change *to false* is worth
   a look first), `--limit 100 --confirm`, `--confirm`; the **`data-links`** refresh
   (`--max-age-days 180` on the Europe PMC fetches, 30 on the EBI Search dumps; free) when due. A
   data-links build that emits a slug with no entry in `curation_criteria/data_resources_vocab.json`
   stops here for a vocabulary release (the `data-links` skill says how).
7. **Post-load checklist** (from `moros-write`): ask, then bring production up to date with the
   sibling's `deploy` skill -- restart `observatory-ws` after a data-only load, deploy when the round
   also changed the schema or the apps -- and confirm `https://observatory.dome-ml.org/api/stats`
   shows the new figures, and that `/data` and `/models` load, before calling the round done. Restart the local stack too if it is running
   (`docker compose -f docker-compose-local.yml up -d --build observatory-ws observatory-ui`). Then, in
   `dome-ml-observatory`: reconcile `generate_facet_stats.py --from-api`; refresh every block
   `grep -rn corpus-figures` finds from the restarted `/api/stats` (a handful of dated doc and
   Swagger figures -- the site itself holds no copy, every page reads the API); and if
   `prompts/PROMPT_HASHES.json` gained a `criteria_sha256` or prompt version, add its commit pin to
   both `core/curation-criteria.ts` and `observatory-ws/src/metadata/metadata-urls.ts`.
   `schema-sync` if the shape changed.
8. **Zenodo archive** if `archive_to_zenodo` is yes (free), after the restart:
   `python3 scripts/zenodo_archive.py --check`; if it reports a change, `--no-publish` (exports the
   corpus and the journal totals, copies the schema release and its vocabularies beside them,
   uploads everything into a version draft of the Observatory's record, prints the draft's link).
   Before asking, read one record of the exported file and compare it with the API's answer for
   the same id (`/api/records/<id>`): the archive must hold what the API serves and nothing else
   (`WITHHELD_FIELDS`; AGENTS.md has the case).
   → **Ask:** publish that version (a published version is permanent), and with its files open or
   under an embargo? The draft inherits the latest version's access, and a lapsed embargo is open.
   Then `--publish-draft <id>`, with `--embargo-until YYYY-MM-DD` (or `--open`) to set the access
   first; it is read back before publishing. A record still `restricted` refuses until one of them
   says what its files should be. Report the new version's DOI.
   Then the **release metadata**, which names that DOI and so comes after it:
   `python3 moros_pipeline/scripts/build_release_metadata.py --zenodo-doi <version DOI>` (dry run),
   then `--write`. It writes `metadata/releases/<YYYY-MM>/` in `dome-ml-observatory`; commit it
   there. `/api/catalog` serves the file from the image, so it appears at the next deploy: ask
   whether to deploy now (`docs/release_metadata.md`).
9. **Close.**
   - Re-measure the token profiles from this run's events files
     (`python3 scripts/cost_dashboard.py --events-classification <csv> --events-enrichment <csv>`),
     set `last_incremental_batch_*` in `pricing/token_profiles.yaml`, and regenerate
     `COST_DASHBOARD.md` with `--live --balance`.
   - If `update_processing_page`: the `processing-log` skill (commit only; deploy only if
     `deploy_page` is yes).
   - Update the "Last run" note at the top of `BULK_UPDATE.md`: date, window, counts, billed spend,
     the model that answered.
   - Give the user a short record: date, window fetched, new / classified / loaded / enriched
     counts, the new corpus count, spend projected vs billed, the run ids and rollback paths, and
     anything left undone.
