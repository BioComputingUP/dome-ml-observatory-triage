"""Tests for mapping enrichment events onto document fields."""

from __future__ import annotations

import csv

from load_enrichment import event_to_update, iter_updates
from moros_write import WRITE_MODES

BASE = {
    "record_id": "a2321c32-4f26-5098-8038-b26a44a1c3f4",
    "domain_tier1": '["Computational biology"]',
    "domain_tier2": '["Bioinformatics", "Machine learning"]',
    "domain_tier3": '["Protein interactions"]',
    "learning_paradigm": '["supervised"]',
    "model_family": '["deep learning"]',
    "model_type": '["convolutional neural network"]',
    "rationale": "A deep learning framework for PPI prediction.",
    "vocab_violations": "[]",
    "parse_status": "ok",
    "model_tier": "flash",
    "prompt_version": "e1",
    "vocab_sha256": "41db952f1511",
    "batch_id": "enrich_flash_20260903T000000",
    "input_tokens": "3174",
    "output_tokens": "1988",
    "cache_hit_tokens": "2900",
    "parse_fallback_used": "False",
    "timestamp": "2026-09-03T00:00:00+00:00",
}


def test_domain_tier1_is_unwrapped_from_a_list_to_a_scalar():
    """The event stores every vocab field as a list because the parser treats them uniformly, but
    domain_tier1 is max_tags=1 and the schema declares it a scalar."""
    _, fields = event_to_update(BASE)
    assert fields["content_filters.domain_tier1"] == "Computational biology"


def test_an_empty_domain_tier1_becomes_null_not_an_empty_string():
    _, fields = event_to_update({**BASE, "domain_tier1": "[]"})
    assert fields["content_filters.domain_tier1"] is None


def test_list_fields_stay_lists():
    _, fields = event_to_update(BASE)
    assert fields["content_filters.model_type"] == ["convolutional neural network"]
    assert fields["content_filters.domain_tier3"] == ["Protein interactions"]


def test_token_counts_are_written_as_integers():
    # They are aggregated and compared downstream; "9" > "10" lexically.
    _, fields = event_to_update(BASE)
    assert fields["llm_enrichment.input_tokens"] == 3174
    assert fields["llm_enrichment.cache_hit_tokens"] == 2900
    assert isinstance(fields["llm_enrichment.output_tokens"], int)


def test_parse_fallback_used_is_a_real_boolean():
    _, fields = event_to_update(BASE)
    assert fields["llm_enrichment.parse_fallback_used"] is False
    _, truthy = event_to_update({**BASE, "parse_fallback_used": "True"})
    assert truthy["llm_enrichment.parse_fallback_used"] is True


def test_provider_and_model_id_are_derived_not_read():
    _, fields = event_to_update(BASE)
    assert fields["llm_enrichment.provider"] == "deepseek"
    assert fields["llm_enrichment.model_id"] == "deepseek-v4-flash"


def test_mode_stays_null_because_enrichment_has_no_modes():
    _, fields = event_to_update(BASE)
    assert fields["llm_enrichment.mode"] is None


def test_vocab_sha256_lands_in_ruleset_sha256():
    _, fields = event_to_update(BASE)
    assert fields["llm_enrichment.ruleset_sha256"] == "41db952f1511"


def test_parse_errors_are_skipped_entirely():
    """A half-parsed enrichment is worse than none, and re-running enrich retries them."""
    assert event_to_update({**BASE, "parse_status": "parse_error"}) is None


def test_a_row_with_no_record_id_is_skipped():
    assert event_to_update({**BASE, "record_id": ""}) is None


def test_every_written_path_is_inside_the_enrichment_allowlist():
    """The structural guarantee: enrichment cannot revise a classification, because the writer
    would refuse the path before issuing anything."""
    _, fields = event_to_update(BASE)
    allowed = WRITE_MODES["enrichment"]
    assert set(fields) <= allowed, f"outside the allowlist: {set(fields) - allowed}"
    assert not any(p.startswith("llm_classification") for p in fields)


def test_the_last_event_for_a_record_wins(tmp_path):
    """The event log is append-only and a retry appends rather than replaces, so the newest
    successful event is the verdict. This test previously asserted the *first* -- it was encoding
    a bug the docstring already contradicted."""
    import csv
    path = tmp_path / "events.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(BASE))
        writer.writeheader()
        writer.writerow({**BASE, "parse_status": "parse_error"})
        writer.writerow({**BASE, "model_type": '["an earlier attempt"]'})
        writer.writerow({**BASE, "model_type": '["the newest verdict"]'})
    updates = list(iter_updates(path, limit=None))
    assert len(updates) == 1
    assert updates[0][1]["content_filters.model_type"] == ["the newest verdict"]


def test_record_order_is_first_appearance_so_limit_is_stable(tmp_path):
    """--limit must take a deterministic prefix across re-runs, not whatever order a dict
    happened to end in."""
    import csv
    path = tmp_path / "events.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(BASE))
        writer.writeheader()
        for rid in ("r1", "r2", "r3"):
            writer.writerow({**BASE, "record_id": rid})
        writer.writerow({**BASE, "record_id": "r1", "model_type": '["updated"]'})
    assert [u[0] for u in iter_updates(path, limit=None)] == ["r1", "r2", "r3"]
    assert [u[0] for u in iter_updates(path, limit=2)] == ["r1", "r2"]


def test_malformed_json_in_a_field_yields_an_empty_list_not_a_crash():
    _, fields = event_to_update({**BASE, "model_type": "not json at all"})
    assert fields["content_filters.model_type"] == []


# --- prompt e2 (GLM-5.3 on Z.ai), schema v1.7.0 ---------------------------------------------------

E2 = {**BASE, "model_tier": "glm-5.3-flash", "prompt_version": "e2",
      "vocab_sha256": "c3196ff722d6", "model_use": '["trained in this study", "pretrained, applied as-is"]',
      "family_backfilled": '["ensemble learning<-random forest"]'}


def test_e2_events_name_zai_and_write_model_use():
    _, fields = event_to_update(E2)
    assert fields["llm_enrichment.provider"] == "zai"
    assert fields["llm_enrichment.model_id"] == "glm-5.3-flash"
    assert fields["content_filters.model_use"] == ["trained in this study", "pretrained, applied as-is"]
    assert not any("family_backfilled" in path for path in fields)
    assert set(fields) <= WRITE_MODES["enrichment"]


def test_e1_events_leave_model_use_alone_and_stay_deepseek():
    _, fields = event_to_update(BASE)
    assert "content_filters.model_use" not in fields
    assert fields["llm_enrichment.provider"] == "deepseek"


def test_an_e2_file_is_detected_by_its_header(tmp_path):
    from load_enrichment import carries_e2_fields

    e2_path, e1_path = tmp_path / "e2.csv", tmp_path / "e1.csv"
    for path, row in ((e2_path, E2), (e1_path, BASE)):
        with path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)
    assert carries_e2_fields(e2_path) and not carries_e2_fields(e1_path)


def test_e2_events_are_refused_until_the_corpus_is_at_1_7_0():
    from load_enrichment import e2_schema_problem

    assert "migrate_v1_7_0.py" in e2_schema_problem({"1.6.0": 10, "1.7.0": 5})
    assert e2_schema_problem({"1.7.0": 15}) is None
    assert e2_schema_problem({"1.10.0": 3}) is None  # numeric, not string, comparison
    assert e2_schema_problem({None: 1})


# --- prompt e3 (GLM-5.3-Flash on the EMBL-EBI gateway) ----------------------------------------------

E3 = {**E2, "model_tier": "ebi-glm-5.3-flash", "prompt_version": "e3", "model_id": "zai-org/GLM-5.3-Flash"}


def test_e3_events_name_embl_ebi_and_keep_the_served_model_id_verbatim():
    _, fields = event_to_update(E3)
    assert fields["llm_enrichment.provider"] == "embl-ebi"
    assert fields["llm_enrichment.model_id"] == "zai-org/GLM-5.3-Flash"
    assert fields["llm_enrichment.prompt_version"] == "e3"
    assert fields["content_filters.model_use"] == ["trained in this study", "pretrained, applied as-is"]
    assert set(fields) <= WRITE_MODES["enrichment"]


def test_an_e3_event_without_a_model_id_falls_back_to_none_not_a_guess():
    _, fields = event_to_update({**E3, "model_id": ""})
    assert fields["llm_enrichment.model_id"] is None and fields["llm_enrichment.provider"] == "embl-ebi"


def test_e3_files_need_1_7_0_like_e2(tmp_path):
    from load_enrichment import carries_e2_fields

    path = tmp_path / "e3.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(E3))
        writer.writeheader()
        writer.writerow(E3)
    assert carries_e2_fields(path)


# --- v1.8.0: ingestion cleaning and enrichment_history --------------------------------------------

def test_every_load_needs_the_corpus_at_1_8_0():
    from load_enrichment import schema_problem

    assert "migrate_v1_8_0.py" in schema_problem({"1.7.0": 10, "1.8.0": 5})
    assert schema_problem({"1.8.0": 15}) is None
    assert schema_problem({"1.10.0": 3}) is None


def _prepare(updates, current):
    from enrichment_clean import load_vocab
    from load_enrichment import prepare

    return prepare(updates, current, load_vocab(), "2026-11-20T00:00:00Z")


E1_DOC = {
    "_id": BASE["record_id"],
    "llm_enrichment": {"provider": "deepseek", "prompt_version": "e1",
                       "batch_id": "enrich_flash_20260903T000000", "rationale": "old"},
    "content_filters": {"domain_tier1": "Computational biology", "domain_tier2": ["Bioinformatics"],
                        "domain_tier3": [], "learning_paradigm": ["supervised"],
                        "model_family": ["deep learning"], "model_type": ["CNN"], "model_use": []},
    "enrichment_history": [],
}


def test_an_e3_load_over_an_e1_enrichment_keeps_the_e1_one_in_history():
    doc_id, fields = event_to_update(E3)
    [(out_id, out)], stats, _ = _prepare([(doc_id, fields)], {doc_id: E1_DOC})
    assert out_id == doc_id and stats["superseded"] == 1
    [entry] = out["enrichment_history"]
    assert entry["llm_enrichment"]["prompt_version"] == "e1"
    assert entry["llm_enrichment"]["rationale"] == "old"
    assert entry["content_filters"]["model_type"] == ["CNN"]
    assert entry["superseded_at"] == "2026-11-20T00:00:00Z"
    assert entry["superseded_by"] == {"prompt_version": "e3", "batch_id": E3["batch_id"]}
    assert out["llm_enrichment.prompt_version"] == "e3"
    assert set(out) <= WRITE_MODES["enrichment"]


def test_reloading_the_batch_a_document_already_holds_adds_no_history():
    doc_id, fields = event_to_update(E3)
    held = {**E1_DOC, "llm_enrichment": {"provider": "embl-ebi", "prompt_version": "e3",
                                         "batch_id": E3["batch_id"]}}
    [(_, out)], stats, _ = _prepare([(doc_id, fields)], {doc_id: held})
    assert stats["superseded"] == 0 and "enrichment_history" not in out


def test_an_unenriched_document_gets_no_history():
    doc_id, fields = event_to_update(E3)
    blank = {**E1_DOC, "llm_enrichment": {"provider": None}}
    [(_, out)], stats, _ = _prepare([(doc_id, fields)], {doc_id: blank})
    assert stats["superseded"] == 0 and "enrichment_history" not in out


def test_history_accumulates_oldest_first():
    doc_id, fields = event_to_update({**E3, "batch_id": "enrich_e4_later"})
    held = {**E1_DOC, "llm_enrichment": {"provider": "embl-ebi", "prompt_version": "e3",
                                         "batch_id": E3["batch_id"]},
            "enrichment_history": [{"llm_enrichment": {"provider": "deepseek", "prompt_version": "e1"},
                                    "superseded_at": "x", "superseded_by": {"batch_id": E3["batch_id"]}}]}
    [(_, out)], _, _ = _prepare([(doc_id, fields)], {doc_id: held})
    assert [e["llm_enrichment"]["prompt_version"] for e in out["enrichment_history"]] == ["e1", "e3"]


def test_the_loader_cleans_closed_values_and_reports_each_change():
    doc_id, fields = event_to_update({**E3, "domain_tier2": '["Bioinformatics"]',
                                      "domain_tier3": '["Sequence analysis"]'})
    [(_, out)], stats, rows = _prepare([(doc_id, fields)], {})
    assert out["content_filters.domain_tier2"] == ["Bioinformatics", "Sequence analysis"]
    assert out["content_filters.domain_tier3"] == []
    assert stats["cleaned_documents"] == 1
    assert rows == [(doc_id, "cleaned:c2:domain_tier3:moved_to_domain_tier2:Sequence analysis")]
    assert out["llm_enrichment.vocab_violations"][-1].startswith("cleaned:c2:")


def test_the_loader_applies_the_c2_alias_map_by_default():
    doc_id, fields = event_to_update({**E3, "domain_tier2": '["Endocrinology", "Ophthalmology"]'})
    [(_, out)], stats, rows = _prepare([(doc_id, fields)], {})
    assert out["content_filters.domain_tier2"] == ["Endocrinology and metabolism", "Opthalmology"]
    assert rows == [(doc_id, "cleaned:c2:domain_tier2:alias:Endocrinology->Endocrinology and metabolism"),
                    (doc_id, "cleaned:c2:domain_tier2:alias:Ophthalmology->Opthalmology")]
