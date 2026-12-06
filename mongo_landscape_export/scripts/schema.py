"""Step 24 phase 1, Step 4: converts one CSV row into one grouped, properly-typed MongoDB
document.

Two public builders, deliberately sharing every group helper so their shapes cannot drift:

- `build_document(row)` -- the LLM landscape path, one row of
  `ai_ml_landscape_classified_usable.csv` (Step 23a's classified output). Provenance `"llm"`.
- `build_curated_document(row)` -- the human/registry path (Step 24 phase 2), one row of the
  normalised curated set built by `build_curated_documents.py`. Provenance `"human_curated"` or
  `"registry_confirmed"`.

`test_schema.py::test_both_builders_produce_the_same_shape` is what keeps that promise; if you add
a field to one, the test fails until it is in both.

Schema designed together with Gavin (2026-08-28) -- six groups:

- `identifiers`: pmid / pmcid / doi, plus dome_registry / bioai_repo / huggingface / kaggle /
  zenodo -- external registry/repo cross-references, not in the source CSV at all, always null
  for now (reserved for a future linking pass)
- `publication_metadata`: title / abstract / authors / year / journal / citation_count /
  citation_count_updated / citation_source
- `source`: abstract_source / metadata_repair_sources / decision_provenance, plus a nested
  `access` group (open_access / license / fulltext_available)
- `content_filters`: mesh_headings / pub_types / keywords_author, plus six fields reserved for
  Step 23b's enrichment pass (domain_tier1-3 / learning_paradigm / model_family / model_type) --
  present but null/empty until an enrichment run actually populates them
- `llm_classification` / `llm_enrichment`: deliberately PARALLEL groups (same core field shape:
  provider/model_tier/model_id/mode/rationale/prompt_version/ruleset_sha256/batch_id/timestamp),
  renamed from "deepseek_processed" to be provider-generic. `llm_enrichment` is fully fleshed out
  (every field present, all null) rather than a single null placeholder, so no schema migration is
  needed once an enrichment run lands.

`match_metadata` and `fulltext_source_root` were dropped entirely upstream (Step 3c, confirmed
100% blank) -- no placeholder for them here at all.

Every document also carries a top-level `schema_version` (see `SCHEMA_VERSION` below) -- it
describes the shape of the document itself, not the paper's content or any processing run, so it
doesn't belong inside any of the content groups above; it sits at the top level next to `_id`
instead. Bump it on any change a release carries -- this module's document shape or a vocabulary
file -- so a migration can query `{schema_version: "1.1.0"}` to find documents built under an older
release (`schema/README.md`, "Release procedure").

A top-level `record_modified` (v1.6.0) sits beside it: when the record last changed in a field the
observatory's metadata exposes, the datestamp OAI-PMH harvests by. The builders leave it null;
`load_documents.py` stamps it as it writes. The checked-in reference
copy of an empty document (all fields present, no real data) lives at
`../schema/ai_ml_landscape.schema.json` -- regenerate it with `write_schema_template.py` after any
shape change so it never drifts from what this module actually produces.

Self-contained -- no `dome_triage` import, matching this folder's established "runs outside
Docker" pattern. `TIER_MODEL_IDS` below is a deliberate, documented mirror of
`src/dome_triage/llm_classify/deepseek_client.py:33-36`, not a new data source: every row in the
landscape file was classified by DeepSeek's "flash" tier, which that module maps to the API model
id `deepseek-v4-flash`. The more precise dated snapshot (e.g. `-0731`) is not recoverable -- it was
never persisted per-row anywhere in the pipeline.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any, Optional

# Mirrors deepseek_client.py's TIER_MODEL_IDS -- see module docstring.
TIER_MODEL_IDS = {"flash": "deepseek-v4-flash", "pro": "deepseek-v4-pro"}

# Bump on any change a release carries (document shape or vocabulary) -- see module docstring.
# 1.1.0 (2026-08-28): added identifiers.dome_registry/bioai_repo/huggingface/kaggle/zenodo
# (additive, always null for now -- no existing field changed or removed).
# 1.2.0 (2026-09-03): added source.decision_provenance (so a human/registry decision is no longer
# indistinguishable from a machine one), publication_metadata.citation_count_updated and
# .citation_source (so a populated citation_count says WHEN and FROM WHERE), and started decoding
# HTML entities in title/abstract. All additive -- no existing field changed or removed, and
# `llm_classification.classification` deliberately stays the single queryable classification field
# so the `positives_text` partial index and observatory-ws's canUseTextIndex guard are untouched.
# 1.3.0 (authored 2026-09-14; published by dome-ml-observatory 2026-09-07): added
# publication_metadata.preprint_server (Europe PMC's bookOrReportDetails.publisher, verbatim),
# source.epmc_source (MED / PPR / PMC / AGR / PAT -- the authoritative "is this a preprint" test) and
# identifiers.epmc_id (Europe PMC's own accession, the only way to build a correct
# /article/{source}/{id} link for a preprint). Additive, all null until the capture pass runs --
# see docs/preprint.md.
# 1.4.0 (2026-09-14): added the data_links group -- Europe PMC's data links for the paper.
# has_data / tags / accession_types / db_cross_references come from the core search record;
# fetched_at / sources / link_count / truncated / resources[] / links[] from the annotations API,
# the /datalinks endpoint and the derived BioStudies supplemental entry (build_data_links.py).
# The first array-of-objects fields in the document: each array is one leaf for the write allowlist
# and is replaced and rolled back whole. Additive -- no existing field changed or removed.
# 1.5.0 (2026-09-14): EBI Search's database-side links join data_links for positives, and
# identifiers.dome_registry is filled. No leaf path is added or removed: the change lives inside the
# arrays, whose element shape build_data_links.py owns -- data_links.sources may carry "ebisearch";
# resources[] gain `routes` (every route that found a link to the resource) and `browse_url`;
# links[] gain `matched_by` (pmid | pmcid | doi) and `source_domain` (the EBI Search domain), and
# obtained_by gains ebisearch_xref / ebisearch_domain. The new element keys are optional: a record
# the merge withholds keeps its 1.4.0 elements until a later build completes it.
# 1.5.1 (2026-09-15): no document shape change. Every term in the two modelling vocabularies
# gains ontology_mappings (MeSH, AIO, NCIT, OBI, SWO, STATO and EDAM ids; see
# docs/vocabulary_ontology_mappings.md). The patch bump keeps authored, published and live on
# one version.
# 1.6.0 (2026-09-15): added the top-level record_modified -- when the record last changed in a field
# the observatory's metadata projections expose (oai_dc, JSON-LD), UTC to the second
# (YYYY-MM-DDThh:mm:ssZ). OAI-PMH's from/until harvesting and the sitemap's lastmod read it. Null
# from the builders: load_documents.py stamps it on write, moros_write.SafeWriter's stamping modes
# on each document whose values change, and migrate_v1_6_0.py once for the existing corpus.
# Additive -- no existing field changed or removed.
# 1.7.0 (2026-11-16, authored; published and migrated when the release procedure in schema/README.md
# runs): content_filters gains model_use -- how the paper obtains its models (trained in this
# study / fine-tuned or adapted / pretrained, applied as-is / prompted (zero/few-shot)), filled by
# enrichment prompts e2 and e3 (GLM-5.3-Flash; curation_criteria/e2/ and e3/PROVENANCE.md). An empty
# list until an e2/e3 enrichment lands; e1-enriched documents keep [] (e1 never asked). The modelling
# vocabularies become e3's (the production prompt): e2's, a strict superset of e1's (self-supervised;
# active learning, multimodal learning, physics-informed machine learning; three seed types), plus 20
# life-science model types and their aliases, so every e1- and e2-enriched value stays valid.
# Additive -- no existing field changed or removed.
# 1.8.0 (2026-11-20): top-level enrichment_history -- the enrichments a later load superseded, oldest
# first. Each element is the superseded llm_enrichment group, its content_filters enrichment values
# (domain_tier1-3, learning_paradigm, model_family, model_type, model_use), superseded_at and
# superseded_by {prompt_version, batch_id}. Written only by load_enrichment.py when it sets an
# enrichment from a different prompt or batch over an existing one; [] otherwise. The observatory
# reads only the current enrichment. Additive -- no existing field changed or removed.
# 1.9.0 (2026-11-25): no document shape change. A fourth vocabulary, data-resources
# (curation_criteria/data_resources_vocab.json), describes every data-link resource slug: its kind
# (data, ontology, code, ...), who runs it, and whether it is hosted at EMBL-EBI, a Global Core
# Biodata Resource, an ELIXIR Core Data Resource or Deposition Database, and which ELIXIR Nodes run
# it. Documents keep only the slug in data_links.resources[].resource. Minor, because a vocabulary
# is added; migrate_v1_9_0.py moves the stamp only.
# 1.9.1 (2026-11-25): vocabulary only. data-resources gains the ELIXIR Core Data Resource list (copy
# of the ELIXIR page supplied by the project owner), the ELIXIR Deposition Database list, every
# ELIXIR Node, and each resource's Node(s) and host read from its own pages (host_source). v1.9.0
# never reached moros, so migrate_v1_9_1.py stamps 1.8.0 or 1.9.0 straight to 1.9.1.
# 1.9.2 (2026-11-25): vocabulary only. data-resources gains ModelArchive (an ELIXIR Deposition
# Database), one of the three depositors Europe PMC's /datalinks route lists as external links
# (build_data_links.deposit_link). migrate_v1_9_2.py moves the stamp only.
# 1.10.0 (2026-12-06): publication_metadata.journal_ids -- the journal's identifiers as Europe PMC
# gives them on the record (journalInfo.journal.nlmid / issn / essn / isoabbreviation), and `key`,
# the stable journal identity the Observatory groups journals by: "nlm:<nlmid>", else
# "issn:<issn>", else "essn:<essn>". `key` null = never looked up; "" = looked up, Europe PMC named
# no journal identifier (preprints, most books). Title variants of one journal ("PloS one" /
# "PLoS One") share a key, and the key is what the JournalTotals collection (each journal's whole
# Europe PMC output up to the last ingestion point; journal_totals.py) is joined on. Filled by
# build_incoming_documents.py for new batches and by the metadata pass + `load_fields.py --mode
# journal_ids` for the existing corpus. Additive -- no existing field changed or removed.
SCHEMA_VERSION = "1.10.0"

# The three values source.decision_provenance can take. "llm" is every document Step 23a produced;
# the other two come from canonical_dataset.csv's `label_confidence`. Deliberately a flat
# discriminator rather than a second classification field -- see FINALISATION_ROADMAP.md F1.
PROVENANCE_LLM = "llm"
PROVENANCE_HUMAN = "human_curated"
PROVENANCE_REGISTRY = "registry_confirmed"
VALID_PROVENANCE = frozenset({PROVENANCE_LLM, PROVENANCE_HUMAN, PROVENANCE_REGISTRY})

CITATION_SOURCE_EPMC = "europepmc"

# `classification`'s permitted values. There is deliberately no "skipped": a curator declining to
# judge is not a verdict, and the 7 canonical rows carrying it are excluded from the merge rather
# than given a value the schema does not have (FINALISATION_ROADMAP.md F1, decided 2026-09-03).
VALID_CLASSIFICATIONS = frozenset({"positive", "negative", "undeterminable"})

_TRUE_STRINGS = {"true", "y", "yes"}
_FALSE_STRINGS = {"false", "n", "no"}

# A named or numeric HTML entity. Used only to decide whether an unescape pass is worth attempting.
_ENTITY_RE = re.compile(r"&(?:[A-Za-z][A-Za-z0-9]{1,31}|#\d{1,7}|#[xX][0-9A-Fa-f]{1,6});")
# Measured on the real 827,061-row corpus (2026-09-03): every affected `title` is stable after
# exactly ONE unescape pass; 49 of 300,000 `abstract` values need TWO (they were encoded twice
# upstream). 3 is a real safety ceiling, not a guess -- entity decoding strictly shortens the
# string, so the loop terminates on its own; the cap only bounds a pathological input.
_MAX_UNESCAPE_PASSES = 3


def _none_if_blank(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _decode_entities(value: Optional[str]) -> Optional[str]:
    """Repairs HTML-entity-encoded text, repeatedly until stable.

    Real measured shape of the problem (full corpus, 2026-09-03) -- this is why the repair belongs
    here and not in the UI:

    - `title`: 1.85% carry entities (~15.3k records), e.g.
      `Detection of stipe rot disease in &lt;i&gt;Morchella sextelata&lt;/i&gt;`, which renders as
      literal markup in the browser. All stable after one pass.
    - `abstract`: 0.36% carry entities (~2.9k records), and ~135 are encoded TWICE, e.g.
      `dataset size (ranging from &amp;lt;50 to &amp;gt;25,000 subjects)`.
    - `authors`, `journal`, `rationale`: 0.000% -- measured, not assumed. Not decoded, so a future
      reader knows the absence is deliberate.

    The twice-encoded cases are the interesting ones and they settle the design question: they are
    `<` and `>` used as *comparison operators* ("ranging from <50 to >25,000", "Sharpe > 1.5"), so
    decoding all the way to a stable string reproduces exactly what the author wrote. A single
    fixed pass would leave those 135 abstracts displaying `&lt;50`.

    A blanket UI-side decode was rejected in the read side: 1.48% of titles already contain *raw*
    `<i>`/`<sub>` markup, so an entity decode in the view layer would have to guess which angle
    brackets were markup and which were arithmetic. Decoding at ingestion instead
    normalises the encoded group into the same form the raw group already has.
    """
    if value is None:
        return None
    for _ in range(_MAX_UNESCAPE_PASSES):
        if not _ENTITY_RE.search(value):
            break
        decoded = html.unescape(value)
        if decoded == value:
            break
        value = decoded
    return value


def _parse_bool(value: Optional[str]) -> Optional[bool]:
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered in _TRUE_STRINGS:
        return True
    if lowered in _FALSE_STRINGS:
        return False
    return None


def _parse_year(value: Optional[str]) -> Optional[int]:
    """Source CSV stores year as a float-string, e.g. "2025.0"."""
    value = _none_if_blank(value)
    if value is None:
        return None
    return int(float(value))


def _parse_int(value: Optional[str]) -> Optional[int]:
    value = _none_if_blank(value)
    if value is None:
        return None
    return int(float(value))


def _parse_json_list(value: Optional[str]) -> list:
    value = _none_if_blank(value)
    if value is None:
        return []
    return json.loads(value)


def _parse_json_object(value: Optional[str]) -> dict:
    value = _none_if_blank(value)
    if value is None:
        return {}
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError(f"expected a JSON object, got {type(parsed).__name__}")
    return parsed


def _resolve_open_access(is_open_access: str, license_checked: str, epmc_is_open_access: str) -> Optional[bool]:
    """EPMC's freshly-fetched flag wins when a real lookup happened (confirmed with Gavin,
    2026-08-28 -- 395/738,198 rows disagreed with the original pipeline value, and the EPMC value
    is treated as canonical). Falls back to the original `is_open_access` column when there was no
    license lookup at all (no pmid, or a genuine EPMC miss) or EPMC returned no flag."""
    if license_checked.strip() == "True":
        resolved = _parse_bool(epmc_is_open_access)
        if resolved is not None:
            return resolved
    return _parse_bool(is_open_access)


def _resolve_license(license_value: str, license_checked: str) -> Optional[str]:
    """"" (empty string) means "looked up, EPMC disclosed none" -- distinct from None, which means
    "never looked up" (no pmid, or a genuine EPMC miss -- see join_license.py)."""
    if license_checked.strip() == "True":
        return license_value  # may legitimately be "" -- looked up, none disclosed
    return None


def _resolve_dome_registry(value: Optional[str], checked: Optional[str]) -> Optional[str]:
    """`identifiers.dome_registry` on the licence convention: the DOME Registry entry id when one
    names the paper, "" when the registry was looked up and none does, None when never looked up."""
    if (checked or "").strip() == "True":
        return (value or "").strip()
    return None


# ---------------------------------------------------------------------------
# Group builders -- shared by both public builders so their shapes cannot drift.
# ---------------------------------------------------------------------------


def _identifiers(row: dict[str, str]) -> dict[str, Any]:
    return {
        "pmid": _none_if_blank(row["pmid"]),
        "pmcid": _none_if_blank(row["pmcid"]),
        "doi": _none_if_blank(row["doi"]),
        # Europe PMC's own accession for the record the metadata came from ("PPR18364",
        # "40703513", "PMC1234567"). `.get()`: a staging row built before the capture pass has
        # legitimately never had it looked up (v1.3.0).
        "epmc_id": _none_if_blank(row.get("epmc_id")),
        # v1.5.0: the DOME Registry entry naming the paper, from the data-links build's EBI Search
        # route (pid_identifiers.csv). "" = looked up, none names it; None = never looked up.
        "dome_registry": _resolve_dome_registry(row.get("dome_registry"),
                                                row.get("dome_registry_checked")),
        # Reserved for the cross-links pass (cross_links/README.md): null until it runs.
        "bioai_repo": None,
        "huggingface": None,
        "kaggle": None,
        "zenodo": None,
    }


JOURNAL_ID_COLUMNS = ("journal_nlmid", "journal_issn", "journal_essn", "journal_iso_abbreviation")
JOURNAL_KEY_PATTERN = r"^(nlm:[0-9A-Za-z]+|issn:[0-9]{4}-[0-9]{3}[0-9X]|essn:[0-9]{4}-[0-9]{3}[0-9X])$"


def journal_key(nlmid: Any, issn: Any, essn: Any) -> str:
    """The journal's grouping key: "nlm:<nlmid>", else "issn:<ISSN>", else "essn:<ISSN>", else "".
    THE one rule -- the JournalTotals fetch and the Observatory's Journals page key on exactly this,
    so a second spelling of it anywhere would split a journal in two."""
    nlmid = str(nlmid or "").strip()
    issn = str(issn or "").strip().upper()
    essn = str(essn or "").strip().upper()
    if nlmid:
        return f"nlm:{nlmid}"
    if issn:
        return f"issn:{issn}"
    if essn:
        return f"essn:{essn}"
    return ""


def journal_ids(row: dict[str, str]) -> dict[str, Any]:
    """`publication_metadata.journal_ids` (v1.10.0). A row that was looked up
    (`journal_ids_checked` true) gets its identifiers and a `key`, "" when Europe PMC named none; a
    row never looked up gets every leaf null -- the same "null means never looked up" convention as
    the licence and the DOME Registry id."""
    if (row.get("journal_ids_checked") or "").strip().lower() != "true":
        return {"key": None, "nlmid": None, "issn": None, "essn": None, "iso_abbreviation": None}
    nlmid = _none_if_blank(row.get("journal_nlmid"))
    issn = _none_if_blank((row.get("journal_issn") or "").upper())
    essn = _none_if_blank((row.get("journal_essn") or "").upper())
    return {
        "key": journal_key(nlmid, issn, essn),
        "nlmid": nlmid,
        "issn": issn,
        "essn": essn,
        "iso_abbreviation": _none_if_blank(row.get("journal_iso_abbreviation")),
    }


def _publication_metadata(row: dict[str, str]) -> dict[str, Any]:
    """`citation_count_updated` / `citation_source` are read with `.get()` on purpose: the citation
    fetch is a separate staging stage (`join_citations.py`), so a document built before that stage
    has legitimately never had a count looked up. All three null together carries exactly that
    meaning -- the same "null means never looked up" convention `_resolve_license` uses."""
    return {
        "title": _decode_entities(_none_if_blank(row["title"])),
        "abstract": _decode_entities(_none_if_blank(row["abstract"])),
        "authors": _none_if_blank(row["authors"]),
        "year": _parse_year(row["year"]),
        "journal": _none_if_blank(row["journal"]),
        # v1.10.0: the journal's identifiers and the grouping key (journal_ids()).
        "journal_ids": journal_ids(row),
        # The preprint server's own name as Europe PMC gives it (bookOrReportDetails.publisher);
        # null on journal articles and on preprints the capture pass has not reached (v1.3.0).
        "preprint_server": _none_if_blank(row.get("preprint_server")),
        "citation_count": _parse_int(row["citation_count"]),
        "citation_count_updated": _none_if_blank(row.get("citation_count_updated")),
        "citation_source": _none_if_blank(row.get("citation_source")),
    }


def _source(row: dict[str, str], decision_provenance: str) -> dict[str, Any]:
    if decision_provenance not in VALID_PROVENANCE:
        raise ValueError(
            f"decision_provenance must be one of {sorted(VALID_PROVENANCE)}, got {decision_provenance!r}"
        )
    return {
        "abstract_source": _none_if_blank(row["abstract_source"]),
        "metadata_repair_sources": _none_if_blank(row["metadata_repair_sources"]),
        # Who decided this record's classification. Never null -- a document with no answer here
        # would be exactly the ambiguity this field was added to remove.
        "decision_provenance": decision_provenance,
        # Which Europe PMC index the record came from: MED, PPR, PMC, AGR, ETH, CTX, ... "PPR" is the
        # authoritative preprint marker; `pub_types` containing "Preprint" is the proxy until this
        # is populated (v1.3.0).
        "epmc_source": _none_if_blank(row.get("epmc_source")),
        "access": {
            "open_access": _resolve_open_access(
                row["is_open_access"], row["license_checked"], row["epmc_is_open_access"]
            ),
            "license": _resolve_license(row["license"], row["license_checked"]),
            "fulltext_available": _parse_bool(row["fulltext_available"]),
        },
    }


def _content_filters(row: dict[str, str]) -> dict[str, Any]:
    return {
        "mesh_headings": _parse_json_list(row["mesh_headings"]),
        "pub_types": _parse_json_list(row["pub_types"]),
        "keywords_author": _parse_json_list(row["keywords_author"]),
        # Reserved for the enrichment pass (Step 23b) -- see module docstring.
        "domain_tier1": None,
        "domain_tier2": [],
        "domain_tier3": [],
        "learning_paradigm": [],
        "model_family": [],
        "model_type": [],
        # v1.7.0: filled by enrichment prompt e2 only (see the version history above).
        "model_use": [],
    }


# The data_links leaves the link fetch produces, carried in ONE JSON-encoded staging cell
# (`data_links_json`, written by moros_pipeline/scripts/build_data_links.py) because they are
# written together or not at all. The four summary leaves come as plain columns from the search
# record instead. `moros_write.py::DATA_LINKS_LINK_FIELDS` mirrors this tuple.
DATA_LINKS_LINK_FIELDS = ("fetched_at", "sources", "link_count", "truncated", "resources", "links")


def _data_links(row: dict[str, str]) -> dict[str, Any]:
    """Europe PMC's data links for the paper (v1.4.0). Every key is read with `.get()`, on the
    same "null means never looked up" convention as the citation and licence fields:

    - the four summary leaves are captured from the `core` search record (`hasData`,
      `dataLinksTagsList`, `tmAccessionTypeList`, `dbCrossReferenceList`); a row built before the
      pipeline captured them has legitimately never had them looked up, so `has_data` is None;
    - the six link leaves come from a separate fetch (annotations API, /datalinks, the derived
      BioStudies entry) and arrive together in `data_links_json`; `fetched_at` is None until it
      runs, and a fetch that finds nothing sets `fetched_at`, `link_count: 0`, `resources: []`.

    `resources` (one entry per linked resource, always complete) and `links` (the capped detail)
    are arrays of objects -- the first in the document. Their element shape is owned by
    `build_data_links.py`; this builder carries them through verbatim.
    """
    detail = _parse_json_object(row.get("data_links_json"))
    link_count = detail.get("link_count")
    truncated = detail.get("truncated")
    return {
        "has_data": _parse_bool(row.get("has_data")),
        "tags": _parse_json_list(row.get("data_links_tags")),
        "accession_types": _parse_json_list(row.get("accession_types")),
        "db_cross_references": _parse_json_list(row.get("db_cross_references")),
        "fetched_at": _none_if_blank(detail.get("fetched_at")),
        "sources": list(detail.get("sources") or []),
        "link_count": None if link_count is None else int(link_count),
        "truncated": None if truncated is None else bool(truncated),
        "resources": list(detail.get("resources") or []),
        "links": list(detail.get("links") or []),
    }


def _empty_enrichment() -> dict[str, Any]:
    """Parallel to llm_classification, fully fleshed out (not a single null) -- see module
    docstring. All null until an enrichment run actually populates it."""
    return {
        "provider": None,
        "model_tier": None,
        "model_id": None,
        "mode": None,
        "rationale": None,
        "prompt_version": None,
        "ruleset_sha256": None,
        "batch_id": None,
        "timestamp": None,
        "vocab_violations": None,
        "parse_status": None,
        "input_tokens": None,
        "output_tokens": None,
        "cache_hit_tokens": None,
        "parse_fallback_used": None,
    }


def _validate_classification(value: Optional[str]) -> Optional[str]:
    if value is not None and value not in VALID_CLASSIFICATIONS:
        raise ValueError(
            f"classification must be one of {sorted(VALID_CLASSIFICATIONS)} or blank, got "
            f"{value!r} -- 'skipped' in particular has no schema value and must be filtered "
            f"upstream, not coerced here"
        )
    return value


def _llm_classification(row: dict[str, str]) -> dict[str, Any]:
    model_tier = _none_if_blank(row["model_tier"])
    return {
        "provider": "deepseek",
        "model_tier": model_tier,
        "model_id": TIER_MODEL_IDS.get(model_tier),
        "mode": _none_if_blank(row["mode"]),
        "classification": _validate_classification(_none_if_blank(row["classification"])),
        "rationale": _none_if_blank(row["rationale"]),
        "prompt_version": _none_if_blank(row["prompt_version"]),
        "ruleset_sha256": _none_if_blank(row["criteria_sha256"]),
        "batch_id": _none_if_blank(row["batch_id"]),
        "timestamp": _none_if_blank(row["timestamp"]),
    }


def _curated_classification(row: dict[str, str]) -> dict[str, Any]:
    """A human or registry decision, written into the same group and the same `classification`
    field every query, facet and index already reads.

    The six model-describing fields are null because no model was involved -- and
    `source.decision_provenance` is what actually *says* "human", since a null provider only fails
    to say "machine". Nothing here invents a rationale: `curation_rationale` is assembled by
    `build_curated_documents.py` from the record's real `sources` list and `cross_curate_notes`.
    """
    return {
        "provider": None,
        "model_tier": None,
        "model_id": None,
        "mode": None,
        "classification": _validate_classification(_none_if_blank(row["label"])),
        "rationale": _none_if_blank(row["curation_rationale"]),
        "prompt_version": None,
        "ruleset_sha256": None,
        "batch_id": _none_if_blank(row["curation_batch_id"]),
        "timestamp": _none_if_blank(row["curation_timestamp"]),
    }


# ---------------------------------------------------------------------------
# Public builders
# ---------------------------------------------------------------------------


def build_document(row: dict[str, str]) -> dict[str, Any]:
    """`row` is one dict from `csv.DictReader` over `ai_ml_landscape_classified_usable.csv` (all
    string values, `pid` already present as a column -- see add_pid_column.py). Pure, no I/O."""
    return {
        "_id": row["pid"],
        "schema_version": SCHEMA_VERSION,
        "record_modified": None,
        "identifiers": _identifiers(row),
        "publication_metadata": _publication_metadata(row),
        "source": _source(row, PROVENANCE_LLM),
        "content_filters": _content_filters(row),
        "data_links": _data_links(row),
        "llm_classification": _llm_classification(row),
        "llm_enrichment": _empty_enrichment(),
        "enrichment_history": [],
    }


def build_curated_document(row: dict[str, str]) -> dict[str, Any]:
    """`row` is one dict from the normalised curated CSV built by `build_curated_documents.py`:
    the landscape file's column names, plus `label`, `label_confidence`, `curation_rationale`,
    `curation_timestamp` and `curation_batch_id`. Pure, no I/O.

    `label_confidence` maps 1:1 onto `source.decision_provenance`; anything else raises, because a
    `heuristic_candidate` row has no business in the published corpus (it was fetched with the
    structural inverse of the AI/ML query -- FINALISATION_ROADMAP.md §2)."""
    confidence = _none_if_blank(row["label_confidence"])
    if confidence not in (PROVENANCE_HUMAN, PROVENANCE_REGISTRY):
        raise ValueError(
            f"label_confidence must be {PROVENANCE_HUMAN!r} or {PROVENANCE_REGISTRY!r} to be "
            f"published, got {confidence!r}"
        )
    return {
        "_id": row["pid"],
        "schema_version": SCHEMA_VERSION,
        "record_modified": None,
        "identifiers": _identifiers(row),
        "publication_metadata": _publication_metadata(row),
        "source": _source(row, confidence),
        "content_filters": _content_filters(row),
        "data_links": _data_links(row),
        "llm_classification": _curated_classification(row),
        "llm_enrichment": _empty_enrichment(),
        "enrichment_history": [],
    }
