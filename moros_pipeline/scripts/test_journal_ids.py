"""Tests for schema v1.10.0's journal identifiers: the capture off a `core` record (new batches and
the backfill read it the same way), the header guard on the metadata state file, the join to
document ids, and the `journal_ids` load mapper."""

from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

import pytest

import build_incoming_documents as bi
import fetch_epmc_metadata as fm
import join_journal_ids as jj
import load_fields as lf

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "mongo_landscape_export" / "scripts"))
import schema  # noqa: E402

MED = {"id": "31004", "source": "MED", "pmid": "31004", "title": "t", "pubYear": "2019",
       "journalInfo": {"journal": {"title": "Bioinformatics (Oxford, England)",
                                   "isoabbreviation": "Bioinformatics", "issn": "1367-4803",
                                   "essn": "1367-4811", "nlmid": "9808944"}}}
PPR = {"id": "PPR1", "source": "PPR", "doi": "10.1101/1", "title": "t",
       "bookOrReportDetails": {"publisher": "bioRxiv"}}


# -- capture -------------------------------------------------------------------------------------


def test_the_journal_ids_are_read_off_the_core_record():
    assert fm.journal_fields(MED) == {"journal_nlmid": "9808944", "journal_issn": "1367-4803",
                                      "journal_essn": "1367-4811",
                                      "journal_iso_abbreviation": "Bioinformatics"}
    assert fm.journal_fields(PPR) == {c: "" for c in fm.JOURNAL_COLUMNS}


def test_an_issn_check_digit_x_is_upper_cased():
    record = {"journalInfo": {"journal": {"issn": "0000-000x"}}}
    assert fm.journal_fields(record)["journal_issn"] == "0000-000X"


def test_a_new_batch_and_the_backfill_read_the_journal_the_same_way():
    row = bi.epmc_record_to_row(MED)
    meta = fm.record_to_row("pmid", "31004", MED, "now")
    for column in fm.JOURNAL_COLUMNS:
        assert row[column] == meta[column]
    assert row["journal_ids_checked"] == "True"
    assert set(meta) == set(fm.OUTPUT_COLUMNS)


def test_the_journal_columns_are_appended_after_the_existing_ones():
    """A reader that indexes the old columns by position must not move."""
    assert fm.OUTPUT_COLUMNS[-4:] == list(fm.JOURNAL_COLUMNS)
    assert fm.OUTPUT_COLUMNS.index("fetched_at") == len(fm.OUTPUT_COLUMNS) - 5


def test_a_pre_v1_10_0_state_file_keeps_its_own_columns_and_anything_else_is_refused(tmp_path):
    old = tmp_path / "epmc_metadata.csv"
    old.write_text(",".join(fm.PRE_V1_10_0_COLUMNS) + "\n", encoding="utf-8")
    assert fm.output_fieldnames(old) == fm.PRE_V1_10_0_COLUMNS   # the data-links refresh still runs
    fresh = tmp_path / "epmc_metadata_v1_10_0.csv"
    assert fm.output_fieldnames(fresh) == fm.OUTPUT_COLUMNS      # absent: the full columns
    fresh.write_text(",".join(fm.OUTPUT_COLUMNS) + "\n", encoding="utf-8")
    assert fm.output_fieldnames(fresh) == fm.OUTPUT_COLUMNS
    odd = tmp_path / "odd.csv"
    odd.write_text("key_type,key,something_else\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="refusing to append"):
        fm.output_fieldnames(odd)


def test_appending_to_an_old_file_writes_rows_aligned_with_its_header(tmp_path):
    old = tmp_path / "epmc_metadata.csv"
    old.write_text(",".join(fm.PRE_V1_10_0_COLUMNS) + "\n", encoding="utf-8")
    with old.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fm.output_fieldnames(old), extrasaction="ignore")
        writer.writerow(fm.record_to_row("pmid", "31004", MED, "t1"))
    rows = list(csv.DictReader(old.open(encoding="utf-8")))
    assert rows[0]["epmc_id"] == "31004" and rows[0]["fetched_at"] == "t1"
    assert None not in rows[0]                                    # no overflow columns


# -- the schema ----------------------------------------------------------------------------------


def test_the_key_prefers_nlm_then_issn_then_essn():
    assert schema.journal_key("9808944", "1367-4803", "1367-4811") == "nlm:9808944"
    assert schema.journal_key("", "1367-4803", "1367-4811") == "issn:1367-4803"
    assert schema.journal_key(None, None, "1367-4811") == "essn:1367-4811"
    assert schema.journal_key("", "", "") == ""
    assert schema.journal_key("", "0000-000x", "") == "issn:0000-000X"
    for key in ("nlm:9808944", "issn:1367-4803", "essn:0000-000X"):
        assert re.match(schema.JOURNAL_KEY_PATTERN, key)
    for bad in ("", "nlm:", "issn:1367 4803", "Bioinformatics"):
        assert not re.match(schema.JOURNAL_KEY_PATTERN, bad)


def test_never_looked_up_is_null_and_looked_up_with_none_is_an_empty_key():
    assert schema.journal_ids({}) == {"key": None, "nlmid": None, "issn": None, "essn": None,
                                      "iso_abbreviation": None}
    assert schema.journal_ids({"journal_ids_checked": "True"})["key"] == ""
    row = {"journal_ids_checked": "True", **fm.journal_fields(MED)}
    assert schema.journal_ids(row) == {"key": "nlm:9808944", "nlmid": "9808944",
                                       "issn": "1367-4803", "essn": "1367-4811",
                                       "iso_abbreviation": "Bioinformatics"}


# -- join and load -------------------------------------------------------------------------------


def _write(path: Path, columns: list[str], rows: list[dict]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({c: row.get(c, "") for c in columns})
    return path


def test_the_join_keys_on_our_row_and_writes_answered_records_only(tmp_path):
    keys = _write(tmp_path / "keys.csv", ["pid", "pmid", "pmcid", "doi", "is_preprint"], [
        {"pid": "a", "pmid": "31004", "is_preprint": "False"},
        {"pid": "b", "doi": "10.1101/1", "is_preprint": "True"},
        {"pid": "c", "pmid": "99", "is_preprint": "False"},       # Europe PMC never answered
    ])
    meta = _write(tmp_path / "meta.csv", fm.OUTPUT_COLUMNS, [
        fm.record_to_row("pmid", "31004", MED, "t1"),
        fm.record_to_row("ppr_doi", "10.1101/1", PPR, "t1"),
        fm.miss_row("pmid", "99", "t1"),
    ])
    out = tmp_path / "pid_journal_ids.csv"
    stats = jj.join(keys, meta, out)
    rows = {r["pid"]: r for r in csv.DictReader(out.open(encoding="utf-8"))}
    assert set(rows) == {"a", "b"}
    assert rows["a"]["journal_nlmid"] == "9808944"
    assert rows["b"]["journal_nlmid"] == rows["b"]["journal_issn"] == ""
    assert (stats["with_nlmid"], stats["no_journal_id"], stats["not_answered"]) == (1, 1, 1)


def test_a_later_miss_does_not_erase_an_earlier_answer(tmp_path):
    meta = _write(tmp_path / "meta.csv", fm.OUTPUT_COLUMNS, [
        fm.record_to_row("pmid", "31004", MED, "t1"),
        fm.miss_row("pmid", "31004", "t2"),
    ])
    assert jj.load_journal_metadata(meta)[("pmid", "31004")]["journal_nlmid"] == "9808944"


def test_the_join_refuses_a_metadata_file_from_before_v1_10_0(tmp_path):
    old = _write(tmp_path / "old.csv", fm.OUTPUT_COLUMNS[:-4], [])
    with pytest.raises(SystemExit, match="before v1.10.0"):
        jj.load_journal_metadata(old)


def test_the_load_mapper_writes_all_five_leaves_through_the_schema_rule():
    pid, update = lf.journal_ids_row_to_update({"pid": "a", **fm.journal_fields(MED)})
    assert pid == "a"
    assert update == {
        "publication_metadata.journal_ids.key": "nlm:9808944",
        "publication_metadata.journal_ids.nlmid": "9808944",
        "publication_metadata.journal_ids.issn": "1367-4803",
        "publication_metadata.journal_ids.essn": "1367-4811",
        "publication_metadata.journal_ids.iso_abbreviation": "Bioinformatics",
    }
    _, empty = lf.journal_ids_row_to_update({"pid": "b", **fm.journal_fields(PPR)})
    assert empty["publication_metadata.journal_ids.key"] == ""
    assert lf.journal_ids_row_to_update({"pid": ""}) is None
    assert "journal_ids" in lf.DEFAULT_INPUTS
