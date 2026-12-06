# What was measured, so nobody has to rediscover it

The record of what running this pipeline against the real services showed: limits, throughput,
failure modes and the numbers behind decisions the code now encodes. It was part of
[`moros_pipeline/README.md`](../moros_pipeline/README.md), which is now the runbook only. Entries are
dated where the date matters; nothing here is a procedure to follow. Commands are relative to
`moros_pipeline/scripts/` and run in the `tools` container.

## Loading, fetching and the LLM runs

- **`mongoimport` cannot complete a load against this server.** It stalls around 17% of a 21.4MB
  file, reports `use of closed network connection`, and exits non-zero having written exactly one
  1,000-document batch — three attempts, same result. It also reported `0 document(s) imported
  successfully` for a batch that *had* landed. The same host took 811,036 pymongo bulk writes with
  zero errors, so `load_documents.py` uses `ReplaceOne(upsert=True)` and treats the collection count
  as the only honest authority. Both roadmaps name `mongoimport`; this is why the code does not.
- **Europe PMC `citedByCount` is in the cheap `resultType=lite`** (the licence fetch needs `core`).
  Per-pass URI byte ceilings, binary-searched live: pmid 300/chunk, doi 120 (150 works, 200 → HTTP
  414), pmcid 200. Measured yield: pmid 99.6%, pmcid 100%, doi 80.7% — 98.1% overall.
- **A lexical prefix is not a sample.** The first 480 no-pmid DOIs are a single cluster of Cochrane
  reviews EPMC does not index by DOI, giving a 10.2% hit rate where the real population yields
  80.0%. `--limit` therefore takes a seeded random sample.
- **HTML entities in `title` and `abstract` are decoded to stability, not once.** 1.85% of titles
  and 0.36% of abstracts carry entities; ~135 abstracts are encoded *twice*, and those are `<`/`>`
  used as comparison operators ("ranging from <50 to >25,000"). `authors`, `journal` and
  `rationale` measured 0.000% affected and are deliberately left alone.
- **A detached `docker compose run` exits non-zero while its container keeps working — never
  retry on that exit code.** `docker-compose.yml` sets `tty: true` on the `pipeline` service for
  interactive use. Detached (`nohup`/`setsid`/background), the compose *client* returns 1 and
  produces no output, but **the container is still running and still doing the work**, writing to
  the mounted volume as normal. `-T` suppresses the TTY allocation but does not change this.

  This is a trap with teeth: a retry loop that treats exit 1 as failure starts another container
  on top of the one still running. That happened here — **ten concurrent containers**, all
  enriching overlapping records, producing 3,935 event rows for 1,424 records and **$9.63 of
  duplicated paid work**.

  The rule: for any long detached run, **judge progress by the output file, and start a new
  container only when `docker ps` confirms none is running.** `/tmp/enrich_supervisor.sh`'s shape
  is the pattern — poll unique record count, check `docker ps`, never trust the exit code.
- **Don't rebuild the image or start a second `docker compose run` while a job is in flight.**
  Resumability makes the disruption recoverable, not free.
- **Licence is fetched by three keys, not just pmid.** The original
  `epmc_licensing/fetch_licensing.py` builds `EXT_ID:` clauses under `SRC:MED`, so the 67,985
  corpus records with no pmid were structurally unfetchable from the day it ran -- recorded as
  "unmatched", which reads like an EPMC coverage limit rather than a key-choice one. 74,472
  documents sat at `license: null` because of it. `fetch_citations.py --with-licence` reuses the
  `pmid -> doi -> pmcid` passes and closes that.
- **`""` and `null` are different licence answers and must stay different.** `null` is "never
  looked up"; `""` is "looked up, EPMC disclosed none". A key EPMC cannot answer therefore has to
  be written as `""`, not dropped -- dropping it leaves the document `null` and every future
  backfill fetches it again, forever. 12,980 DOI-keyed lookups hit this: EPMC returns the paper as
  a PMC-source record carrying neither the DOI nor a licence, so it cannot be attributed to one of
  the 120 keys in the chunk, but "no licence disclosed for this key" is still true.
- **`reasoning_effort` is not a cost lever, and thinking cannot be turned down.** Measured over
  four paired 100-record arms (`thinking_ablation/` Round 3): `low` cost 2% *more* than the default
  with six times the violations, and every thinking-enabled arm spends 98% of its output on
  reasoning whatever level is requested. A hierarchical domain rendering saved nothing either, and
  a cheap-first two-pass has a useless trigger — violations do not predict disagreement (0% of
  records agree on all six fields even when the cheap pass flags none). Tokens × list price put
  enrichment at $4.07/1,000 records on V4-Flash while the bill was about $10/1,000; on V4.1 Flash it is
  billed at about **$1.80/1,000**, measured, and that is the price.
- **`enrich` needs a larger token budget than `classify`.** At the inherited `max_tokens=6000`, 12
  of 25 Bioinformatics records came back as `parse_error` with `output_tokens` of *exactly* 6000 —
  truncated mid-JSON. Raising it to 16,000 took that to 0 of 25. Billing is per token generated,
  not per the ceiling.

## Europe PMC data links and identity — the retrospective pass

Four routes, each used for what it is best at, and every one run hot: `--max-workers` defaults to
64, per-request timeouts are short, retries happen only on 429/5xx, and every `--limit` sample
prints achieved calls/s and the error rate so the worker count for the full run is a measurement,
not a guess. Raise workers between runs until errors appear.

| Route | Endpoint | Batching | Targets | Calls for the corpus |
|---|---|---|---|---|
| Identity + summary | `/search`, `resultType=core` | 300 pmids / 120 DOIs / 200 pmcids per call | every document | ~3,400 |
| Text-mined accessions | `annotations_api/annotationsByArticleIds` | 8 ids per call (hard limit) | `hasTMAccessionNumbers` Y (~50%) | ~53,000 |
| Scholix residual | `/{source}/{id}/datalinks` | none (one GET per record) | db cross-refs or `related_data` (~1.6%) | ~13,300 |
| FTP dump (optional) | `ftp.ebi.ac.uk/pub/databases/pmc/TextMinedTerms/` | whole files | local join | 0 |

```bash
cd scripts
python3 ../../scripts/export_corpus_keys.py
python3 fetch_epmc_metadata.py --limit 3000 && python3 fetch_epmc_metadata.py
python3 fetch_annotations.py  --limit 3000 && python3 fetch_annotations.py --max-workers 128
python3 fetch_datalinks.py    --limit 3000 && python3 fetch_datalinks.py
python3 build_data_links.py --report-only     # unmapped schemes / DOI prefixes -> datalinks_resources.py
python3 build_data_links.py
python3 migrate_v1_4_0.py && python3 migrate_v1_4_0.py --confirm   # after the v1.4.0 release is cut
python3 load_fields.py --mode preprints   && python3 load_fields.py --mode preprints --limit 500 --confirm && python3 load_fields.py --mode preprints --confirm
python3 load_fields.py --mode data_links  && python3 load_fields.py --mode data_links --limit 500 --confirm && python3 load_fields.py --mode data_links --confirm
python3 verify_corpus.py
```

Every fetch is resumable and `--max-age-days` refreshes only what has aged; data citations accrue,
so a data-links refresh every six months is reasonable. `build_data_links.py` never writes a
record's link detail until every route it was targeted for has answered, so `data_links.fetched_at`
is never a claim of completeness for a half-fetched record; `--datalinks-scope none` builds without
the Scholix route when that endpoint is down.

Measured on 2026-09-14:

- **The corpus metadata pass took 372 s.** 3,079 batched `core` calls at 96 workers: 8.3 calls/s,
  ~2,200 records/s, zero failed calls. A 300-id `core` call takes ~11 s server-side, so
  concurrency is the lever, not batch size. 486,160 records have `hasData`, 394,400 have text-mined
  accessions.
- **The corpus annotations pass took 186 s.** 48,668 calls of 8 ids at 128 workers: 262 calls/s,
  zero failed calls; 389,338 records, 2,269,089 text-mined accessions, a 509 MB JSONL.
- **A DOI-keyed chunk mostly cannot be attributed.** 90% of the plain `doi` pass came back as
  PMC-source records carrying no `doi` field; the pmid, pmcid and preprint passes were ~100%.
  The fetch asks every such key again: through the pmcid our corpus row holds, 200 per call
  (10,471 keys in 53 calls), and one by one for the rest (26); 23 s in all. A single quoted-DOI
  `core` query ran at ~3 calls/s at 64 workers, which is why the batched route goes first. Identity
  coverage afterwards: every DOI and PMCID key answered, 10 PMIDs and 3 preprint DOIs that Europe
  PMC has no record for.
- **Europe PMC has more source codes than MED/PPR/PMC/AGR/PAT.** The corpus holds MED 764,679,
  PPR 56,343, PMC 13,906, AGR 1,104, ETH 93 (theses) and CTX 21; schema v1.4.0 lists all of Europe
  PMC's codes.
- **Europe PMC's preprint server names agree with the verified DOI-prefix table** for 55,757 of the
  56,337 preprints it answered. The rest are its own names for the F1000 gateways (`F1000Res`,
  `Open Res Europe`, `Wellcome Open Res`, ...) and abbreviations (`NIHR Open Res`), which the
  API-wins rule keeps, so those cards will read the abbreviated name.
- **`hasData` and `dataLinksTagsList` exist only in `resultType=core`**, not `lite`. The corpus
  search space has 514,655 of 889,637 records with `HAS_DATA:y` (58%); in a 1,182-record corpus
  sample 50% had text-mined accessions, 1.3% curated cross-references, 35% supplementary files.
- **The annotations API takes at most 8 article ids per call** (a ninth returns HTTP 400 with
  "must contain between 1 and 8 values") and answered in 0.12–0.30 s.
- **`/datalinks` returned HTTP 500 for every id tried**, including Europe PMC's own documented
  example, after ~30 s each; `labsLinks` at 32 concurrent workers saw 27% timeouts. It was still
  failing at the end of the corpus run (20 of 20 after retries), so the corpus build used
  `--datalinks-scope none`. It answered again on 2026-11-25 (a spot check of two records, both 200
  with links), so the next data-links refresh should run it across the corpus. That is why the Scholix route is the residual and has short timeouts,
  and why the build can run without it.
- **`PMID:` is not a search field** (0 hits); `EXT_ID:` is, as `build_clause()` already does.
- **A BioStudies supplementary entry needs no call**: a PMC article with supplementary files is
  `S-EPMC<pmcid digits>`.
- **The FTP dump is uneven**: in the 2026-08-31 snapshot eight files had content (doi 423 MB, gen
  137 MB, nct, pdb, refseq, refsnp, rrid, uniprot) and most others were 0 bytes, so it is a
  cross-check, not the primary route.
- **A DOI in a reference list is a citation, not data.** Text-mined DOIs are kept only outside the
  References section and only for a data-repository prefix (`datalinks_resources.DOI_PREFIXES`).
- **`bookOrReportDetails.publisher` is a preprint server only on a PPR record.** Europe PMC fills it
  for 234 MEDLINE health-technology reports (NIHR Journals Library, CADTH), 93 EThOS theses (the
  university) and 17 CTX records as well; the pipeline keeps it only where the source is PPR.
- **BioStudies' supplementary-file mining links some accessions to the resource's own site**, not
  identifiers.org, and gives them no type: GISAID (`gisaid.org/EPI_ISL/`, 33,414 in the first
  200,000 records), OMIM (`omim.org/entry/`, 9,556), Human Protein Atlas, PDBe.
  `datalinks_resources.HOST_SCHEMES` types them by host; an untyped accession is otherwise dropped.
- **The corpus merge took 169 s at a 591 MB peak** in 8 shards, over 509 MB of annotations.
  Result: 846,703 of 846,716 documents with a Europe PMC identity, 56,866 preprints with a server,
  307,148 documents with at least one linked resource, 1,106,450 links across 73 resources
  (BioStudies 270,053 documents, ClinicalTrials.gov 25,137, GEO 20,379, ENA 17,830, PDB 16,743,
  dbSNP 7,482, UniProt 7,005, Zenodo 6,320, ...), and 1,014,393 literature DOIs left out.
- **Text-mined identifiers are not identifiers until cleaned, and a DOI is not a DOI until doi.org
  says so.** Stored verbatim, the first load gave 1,513 documents links that 404
  (`10.5281/zenodo.18675888.`, `10.6084/m9.figshare.24123303”.`, comma lists, `×` for `x`,
  `zenodo.XXXXX`, free-text RRIDs). The rebuild through `link_identifiers.py` repaired 8,955
  identifiers (7,914 RRIDs, 7,869 of all repairs taken from Europe PMC's own resolver URL; 438
  Zenodo, 196 OSF, 147 figshare DOIs), confirmed 16,627 DOI candidates at `doi.org/api/handles`
  in 100 s at 64 workers (166/s, no failures), dropped 395 DOIs doi.org does not have and 181
  accessions nothing clean could be recovered from, and changed 3,504 documents. All 50 sampled
  repaired DOIs resolved. Europe PMC's resolver URL is the better source for RRID and Orphanet
  (clean in 1,809 of 1,883 dirty cases) but repeats the junk for DOIs (5,399 of 5,848), which is
  why DOIs go to doi.org instead.

## EBI Search data links — positives, schema v1.5.0

EBI Search indexes the entries in EMBL-EBI's databases, and in several it mirrors, that name a
paper. Where the entry is an asset from the paper (a deposit, the paper's bio.tools record, its
DOME Registry report, its BioStudies supplementary files), `build_data_links.py` merges it into the
paper's `data_links` beside the Europe PMC routes, for positives only, and fills
`identifiers.dome_registry`. [`docs/data_links_sources.md`](data_links_sources.md) lists
the accepted and refused domains, the dedupe rules and the provenance fields; the accept list is
`moros_pipeline/scripts/ebisearch_resources.py`. Evaluated and decided 2026-09-14.

| Route | Endpoint | Batching | Targets | Measured 2026-09-14 |
|---|---|---|---|---|
| Discovery | `ebisearch/ws/rest/europepmc/entry/{pmid}/xref` | none | every positive PMID | 316,524 calls in 34 min at 256 workers (154/s), 49 connect timeouts |
| Detail | `.../europepmc/entry/{pmid,...}/xref/{domain}?size=100` | 100 PMIDs per call | discovered pairs in domains not dumped | 965 calls in 266 s, 95,351 pairs, no failures |
| Whole-domain dump | `ebisearch/ws/rest/{domain}?query=domain_source:{domain}` | 100 entries per page | the 29 accepted domains of at most 100,000 entries | 356,888 entries in 3,585 calls, 523 s (evaluation: 63 citing domains, 924,858 entries in 9,282 calls) |

```bash
cd scripts
python3 fetch_ebisearch_domains.py --list          # the citing domains
python3 fetch_ebisearch_domains.py                 # the accepted ones, dumped whole (--all-citing: every one)
python3 fetch_ebisearch_xrefs.py discover --limit 3000 && python3 fetch_ebisearch_xrefs.py discover --max-workers 256
python3 fetch_ebisearch_xrefs.py discover --record-failures   # a re-run: record what still fails
python3 fetch_ebisearch_xrefs.py detail            # accepted domains over the cap (--all-domains: every one)
python3 build_data_links.py --report-only          # EBI Search counts, rejected domains, unmatched values
python3 build_data_links.py                        # -> pid_data_links.csv, pid_identifiers.csv
python3 compare_data_links.py --old ../output/pid_data_links.v140.csv --new ../output/pid_data_links.csv
```

- **`size=100` is not optional.** Without it an xref answer carries one reference per entry
  whatever its `referenceCount` (pdbekb for 33024307: 1 of 5). The detail fetch checks every entry
  against the count and asks a short one again.
- **EBI Search keys `europepmc` by PMID only**; PMC and PPR ids answer no domains. The positives
  without a PMID (41,205, 88% preprints in a 1,000 sample) are reached only through the dumps:
  DOI, PMCID and PPR queries against the eight large domains matched none of that sample.
- **Paging stops at 100,000**: `start=100000` answers 200 with no entries, hence the dump cap.
- **Discovery ran 79.7 calls/s at 128 workers and 154/s at 256**, with 0.015% connect timeouts; a
  re-run recovered all but PMID 18575676, which answers 5xx every time.
- **Index quirks the dump tolerates, each the same on every read**: physiome holds an entry with
  no id; ega (EGAS00001006372) and biostudies-arrayexpress (E-MTAB-17162) index one entry twice.
  `_manifest.json` records them per domain.
