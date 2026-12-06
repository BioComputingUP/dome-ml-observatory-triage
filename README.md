# dome-ml-observatory-triage

The data pipeline behind [DOME Observatory](https://observatory.dome-ml.org/). It fetches the
metadata of AI/ML publications from Europe PMC, classifies each one with a validated LLM
second-curator, adds model details to the AI/ML methods papers from controlled vocabularies, and
loads the result into the corpus database (`dome_observatory`, on the host called **moros**).

| Repository | Role | Database access |
|---|---|---|
| **this one** | fetch, classify, enrich, load, refresh | the only writer |
| [`dome-ml-observatory`](https://github.com/BioComputingUP/dome-ml-observatory) | the website, the API and the published schema releases | read-only |

Open work for both is tracked as
[issues on the sister repository](https://github.com/BioComputingUP/dome-ml-observatory/issues).

Each step is run one at a time, by a person or by an agent following [`SKILLS.md`](SKILLS.md),
looking at the output before the next. Nothing that costs money or writes to the database runs
without an explicit confirmation, and every write is a dry run first and reversible afterwards.

## What a refresh does

```
Europe PMC ─▶ fetch what is new ─▶ classify ─▶ add citations, licences, data links ─▶ load
           ─▶ recount journal totals ─▶ enrich the positives ─▶ load ─▶ verify ─▶ archive
```

| Step | What happens | Cost | Skill |
|---|---|---|---|
| 1. Triage | Fetches the search space (`"artificial intelligence" OR "machine learning"`, every Europe PMC source) and keeps only records the database has never seen | free | `triage-fetch` |
| 2. Classification | DeepSeek V4.1 Flash judges each title and abstract against [`CRITERIA.md`](curation_criteria/CRITERIA.md): positive, negative or undeterminable, with a rationale. Prompt `v1`, kappa 0.81 against human curation | about $0.20 per 1,000 records | `classify` |
| 3. Build and load | Citations, licences and data links for the batch; documents are built, loaded, indexed and verified | free | `moros-write`, `data-links` |
| 4. Journal totals | Recounts each journal's whole Europe PMC output, the denominator for the Journals page | free | `journal-totals` |
| 5. Enrichment | GLM-5.3-Flash on the EMBL-EBI gateway tags each positive with its research domain, learning paradigm, model family, model type and model use. Prompt `e3` | about $2.2 per 1,000 records | `enrich` |
| 6. Refreshes | Citation counts, full-text flags and data links on records already loaded | free | `citations-refresh`, `data-links` |
| 7. Release | Release metadata in DCAT and schema.org, the corpus archived to Zenodo ([10.5281/zenodo.22259905](https://doi.org/10.5281/zenodo.22259905)), and an entry on the site's processing history | free | `refresh-cycle`, `processing-log` |

`refresh-cycle` runs all of it in order, asking before every paid or writing step. It is usually
started from the parameter block in [`BULK_UPDATE.md`](BULK_UPDATE.md).

[`docs/processes.md`](docs/processes.md) explains each step and gives its commands.

## Setup

Everything runs in Docker, so the host needs only Docker, git and `gh`. There are two containers:
`pipeline` makes the LLM calls and never touches the database; `tools` runs every other script
([`docker/README.md`](docker/README.md)).

```bash
cp .env.example .env                                 # API keys; the file says which step needs which
cp moros_pipeline/.env.example moros_pipeline/.env   # the database address (internal host, lab VPN)
docker compose build
export HOST_UID=$(id -u) HOST_GID=$(id -g)           # so files the containers write are yours
docker compose run --rm tools python3 moros_pipeline/scripts/verify_corpus.py   # read-only: proves the connection
```

The sister repository is expected beside this one. Config files refer to outside data as
`${DOME_TRIAGE_DATA_ROOT}/...`, which defaults to this repository's parent directory.

## Tests

```bash
docker compose run --rm pipeline pytest --ignore=tests/test_curate_page.py
docker compose run --rm tools bash -c '(cd moros_pipeline/scripts && python -m pytest -q .); (cd mongo_landscape_export/scripts && python -m pytest -q .); (cd schema && python -m pytest -q .)'
docker compose run --rm tools bash -c 'python3 prompts/render_prompts.py --check && python3 scripts/check_no_absolute_paths.py && python3 schema/check_alignment.py'
```

All of them need no server and no network. Every one must pass before and after a change;
[`AGENTS.md`](AGENTS.md) says why the one excluded file is excluded.

## Where things are

| Path | What it is |
|---|---|
| [`AGENTS.md`](AGENTS.md) | The rules: what may never be altered, how writes are kept safe, what has gone wrong before. Read it before changing anything |
| [`SKILLS.md`](SKILLS.md), `.claude/skills/` | One agent skill per process, and the refresh cycle that runs them in order |
| [`docs/`](docs/) | [The processes](docs/processes.md), [enrichment on the EBI gateway](docs/enrichment_ebi.md), [data-link sources](docs/data_links_sources.md), [preprints](docs/preprint.md), [release metadata](docs/release_metadata.md), [ontology mappings](docs/vocabulary_ontology_mappings.md) and [what was measured](docs/moros_pipeline_measurements.md) |
| [`moros_pipeline/`](moros_pipeline/README.md) | Everything that talks to the database, and the fetch machinery. Its README is the refresh runbook and the write-safety model |
| [`mongo_landscape_export/`](mongo_landscape_export/README.md) | The document builders and the document shape (`schema.py`) |
| `src/dome_triage/`, `tests/`, `docker/` | The validated classification and enrichment engine, carried unchanged. Only `llm-classify classify`, `enrich`, `calibrate` and `project-cost` are used here |
| `curation_criteria/`, [`prompts/`](prompts/README.md) | The criteria and vocabularies the prompts are built from, and the rendered prompts with their hashes |
| [`schema/`](schema/README.md) | Alignment with the schema published by the sister repository, and the release procedure |
| [`COST_DASHBOARD.md`](COST_DASHBOARD.md), `pricing/` | What the next runs cost, and the dated prices behind it |
| `epmc_licensing/`, [`cross_links/`](cross_links/README.md) | The original licence table (still a fallback for the builder), and the plan for the reserved identifier fields |

## What "validated" means here

The prompts, the vocabularies, the document schema, the identifier rule and the write allowlists
were validated before they were brought here. Each is versioned by content hash or version number,
and every record carries the ones it was produced under. Changing any of them is a new version with
a re-validation, never an edit in place. [`AGENTS.md`](AGENTS.md) lists them.

## Licence and citation

The source code is MIT ([`LICENSE`](LICENSE)). The curation criteria, prompts, vocabularies, schema,
documentation, and the decisions and rationales the pipeline produces are CC BY 4.0;
[`LICENSING.md`](LICENSING.md) says which is which. Bibliographic metadata and abstracts come from
Europe PMC and keep their own terms. Cite with [`CITATION.cff`](CITATION.cff).

To report a security problem, see [`SECURITY.md`](SECURITY.md).
