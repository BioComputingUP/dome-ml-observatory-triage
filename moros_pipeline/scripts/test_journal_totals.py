"""Hermetic tests for the JournalTotals collection (schema v1.10.0): the cutoff read off the ledger,
the moros-loaded guard, the queries, the per-journal count and its sum check, the key export fold,
the loader's refusals, and SafeWriter's collection binding, scoped upsert and created-document
rollback. No server, no network."""

from __future__ import annotations

import ast
import copy
import csv
import json
import sys
from pathlib import Path

import pytest
import yaml

import fetch_journal_totals as fjt
import load_journal_totals as ljt
import moros_write as mw
from coverage_ledger import CoverageLedger, SearchSpace
from moros_write import SafeWriter, replay_rollback
from test_moros_write import FakeCollection

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "mongo_landscape_export" / "scripts"))
import journal_totals_schema as jts  # noqa: E402

AS_OF = {"ledger_query_sha256": "abc", "pdate_through": "2026-09-10", "idate_through": "2026-09-15"}
BUCKETS = jts.year_buckets(2026)


# -- shape ---------------------------------------------------------------------------------------


def test_the_writer_allowlist_is_the_shape_module_s_field_list():
    assert mw.JOURNAL_TOTALS_FIELDS == jts.JOURNAL_TOTALS_FIELDS
    assert mw.WRITE_MODES["journal_totals"] == frozenset(jts.JOURNAL_TOTALS_FIELDS)
    assert set(jts.template()) - {"_id"} == set(jts.JOURNAL_TOTALS_FIELDS)
    assert mw.MODE_COLLECTIONS == {"journal_totals": jts.JOURNAL_TOTALS_COLLECTION}


def test_the_buckets_run_from_pre_through_the_year_after_the_cutoff():
    assert BUCKETS[0] == "pre" and BUCKETS[1] == "2000" and BUCKETS[-1] == "2027"
    assert len(BUCKETS) == 29


# -- the cutoff ----------------------------------------------------------------------------------


def _space(tmp_path) -> SearchSpace:
    path = tmp_path / "search_space.yaml"
    path.write_text(yaml.safe_dump({"name": "t", "terms": ['"machine learning"'], "combine": "OR",
                                    "sources": [], "date_field": "FIRST_PDATE",
                                    "coverage_start": "2020-01-01"}), encoding="utf-8")
    return SearchSpace.load(path)


def test_the_cutoff_is_the_latest_fetched_window_and_the_indexed_through_day(tmp_path):
    space = _space(tmp_path)
    ledger = CoverageLedger(tmp_path / "ledger.json")
    ledger.record_window(space, "2025-01-01", "2025-12-31", fetched=10, path="a")
    ledger.record_window(space, "2026-01-01", "2026-09-10", fetched=191_536, path="b")
    cutoff = fjt.ledger_cutoff(space, ledger)
    assert cutoff["pdate_through"] == "2026-09-10"
    assert cutoff["idate_through"] == ledger.indexed_through(space)
    assert cutoff["ledger_query_sha256"] == space.sha256()
    assert cutoff["_latest_window"]["fetched"] == 191_536
    assert set(fjt.public_as_of(cutoff)) == set(jts.AS_OF_FIELDS)


def test_an_empty_ledger_has_no_cutoff(tmp_path):
    with pytest.raises(SystemExit, match="no fetched window"):
        fjt.ledger_cutoff(_space(tmp_path), CoverageLedger(tmp_path / "ledger.json"))


class _CountingMoros:
    def __init__(self, held):
        self.held = held

    def count(self, query):
        return self.held


def test_a_fetched_but_unloaded_batch_is_refused():
    cutoff = {"_latest_window": {"from": "2026-01-01", "to": "2026-09-10", "fetched": 191_536}}
    with pytest.raises(SystemExit, match="fetched but not loaded"):
        fjt.check_loaded(_CountingMoros(149_330), cutoff)
    assert fjt.check_loaded(_CountingMoros(192_341), cutoff)["ratio"] > 1


def test_the_queries_or_every_issn_and_bound_both_dates():
    base = fjt.journal_query(["1367-4803", "1367-4811"], AS_OF)
    assert base == ('(ISSN:"1367-4803" OR ISSN:"1367-4811") AND '
                    'FIRST_PDATE:[1900-01-01 TO 2026-09-10] AND FIRST_IDATE:[1900-01-01 TO 2026-09-15]')
    assert fjt.bucket_query(base, "pre").endswith("AND PUB_YEAR:[1000 TO 1999]")
    assert fjt.bucket_query(base, "2020").endswith("AND PUB_YEAR:2020")


# -- the count -----------------------------------------------------------------------------------


ROW = {"key": "nlm:9808944", "nlmid": "9808944", "issns": ["1367-4803", "1367-4811"],
       "title": "Bioinformatics (Oxford, England)"}


def _counter(total, per_bucket, dated=None):
    def count(query):
        if "PUB_YEAR:[1000 TO 9999]" in query:
            return sum(per_bucket.values()) if dated is None else dated
        if "PUB_YEAR:[1000 TO 1999]" in query:
            return per_bucket.get("pre", 0)
        if "PUB_YEAR:" in query:
            return per_bucket.get(query.rsplit(":", 1)[1], 0)
        return total
    return count


def test_a_journal_is_counted_in_every_bucket_and_the_parts_sum_to_the_total():
    doc, calls = fjt.count_journal(_counter(19_722, {"pre": 276, "2020": 19_446}), ROW, AS_OF, "now")
    assert (doc["status"], doc["total"], calls) == ("ok", 19_722, 2 + len(BUCKETS))
    assert list(doc["by_year"]) == BUCKETS and doc["by_year"]["2020"] == 19_446
    assert doc["_id"] == doc["key"] == "nlm:9808944" and doc["as_of"] == AS_OF
    ljt.validate_document(doc, AS_OF)


def test_buckets_that_do_not_add_up_to_the_dated_records_are_refused_not_written():
    with pytest.raises(fjt.SumMismatch):
        fjt.count_journal(_counter(19_722, {"2020": 10_000}, dated=19_722), ROW, AS_OF, "now")


def test_records_without_a_year_count_in_the_total_and_in_no_bucket():
    """Europe PMC holds yearless records (2026-12-06: 364 of one journal's 542)."""
    doc, _ = fjt.count_journal(_counter(542, {"2020": 178}), ROW, AS_OF, "now")
    assert doc["total"] == 542 and sum(doc["by_year"].values()) == 178
    ljt.validate_document(doc, AS_OF)
    years = [""] * 364 + ["2020"] * 178
    doc, _ = fjt.count_journal(_counter(0, {}), ROW, AS_OF, "now", _pager(542, years))
    assert doc["total"] == 542 and doc["by_year"]["2020"] == 178
    ljt.validate_document(doc, AS_OF)


def test_the_loader_refuses_buckets_above_the_total():
    doc, _ = fjt.count_journal(_counter(100, {"2020": 100}), ROW, AS_OF, "now")
    doc["by_year"]["2021"] = 50
    with pytest.raises(ValueError, match="more than the total"):
        ljt.validate_document(doc, AS_OF)


def test_a_journal_with_nothing_indexed_asks_once():
    doc, calls = fjt.count_journal(_counter(0, {}), ROW, AS_OF, "now")
    assert calls == 1 and doc["total"] == 0 and set(doc["by_year"].values()) == {0}


def _pager(total, years):
    def pager(query, max_total):
        if total > max_total:
            return total, None, 1
        return total, list(years), max(1, -(-len(years) // fjt.PAGE_SIZE))
    return pager


def test_a_small_journal_is_paged_and_its_years_tallied():
    years = ["1998"] * 3 + ["2020"] * 1500 + ["2026"] * 10 + [""]   # a record without a year
    doc, calls = fjt.count_journal(_counter(0, {}), ROW, AS_OF, "now", _pager(1514, years))
    assert calls == 2 and doc["total"] == 1514
    assert doc["by_year"]["pre"] == 3 and doc["by_year"]["2020"] == 1500
    assert list(doc["by_year"]) == BUCKETS
    ljt.validate_document(doc, AS_OF)


def test_a_paged_journal_that_came_back_short_is_refused():
    with pytest.raises(fjt.SumMismatch, match="paging returned"):
        fjt.count_journal(_counter(0, {}), ROW, AS_OF, "now", _pager(5000, ["2020"] * 1000))


def test_a_large_journal_falls_back_to_one_count_per_bucket():
    big = fjt.PAGE_MAX_TOTAL + 1
    doc, calls = fjt.count_journal(_counter(big, {"2020": big}), ROW, AS_OF, "now",
                                   _pager(big, []))
    assert calls == 2 + len(BUCKETS) and doc["by_year"]["2020"] == big


class _Resp:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


class _PagingSession:
    """Europe PMC's cursor paging over `years`, PAGE_SIZE at a time."""
    def __init__(self, years):
        self.years, self.calls = years, []

    def get(self, url, params, timeout):
        self.calls.append(params)
        start = 0 if params["cursorMark"] == "*" else int(params["cursorMark"])
        page = self.years[start:start + params["pageSize"]]
        return _Resp({"hitCount": len(self.years), "nextCursorMark": str(start + len(page)),
                      "resultList": {"result": [{"pubYear": y} for y in page]}})


def test_the_pager_follows_the_cursor_to_the_last_record():
    session = _PagingSession(["2020"] * 2500)
    total, years, calls = fjt.epmc_pub_years(session, "q", fjt.PAGE_MAX_TOTAL)
    assert (total, len(years), calls) == (2500, 2500, 3)
    assert session.calls[0]["resultType"] == "lite" and session.calls[0]["cursorMark"] == "*"


def test_the_pager_stops_after_one_page_above_the_cap():
    session = _PagingSession(["2020"] * 2500)
    assert fjt.epmc_pub_years(session, "q", 2000) == (2500, None, 1)


def test_a_key_without_an_issn_is_not_counted_by_title():
    doc, calls = fjt.count_journal(_counter(99, {}), {**ROW, "issns": []}, AS_OF, "now")
    assert calls == 0 and doc["status"] == "no_issn" and doc["total"] is None
    ljt.validate_document(doc, AS_OF)


def test_the_key_fold_merges_title_variants_and_keeps_journals_with_a_positive():
    groups = [
        {"_id": {"k": "nlm:1", "t": "PloS one"}, "n": 10, "pos": 1, "nlmid": "1",
         "issn": ["1932-6203"], "essn": [None]},
        {"_id": {"k": "nlm:1", "t": "PLoS One"}, "n": 30, "pos": 2, "nlmid": "1",
         "issn": [], "essn": ["1932-6203"]},
        {"_id": {"k": "nlm:2", "t": "Quiet"}, "n": 5, "pos": 0, "nlmid": "2",
         "issn": ["0000-0000"], "essn": []},
    ]
    keys = fjt.fold_key_groups(groups, all_screened=False)
    assert [k["key"] for k in keys] == ["nlm:1"]
    assert keys[0] == {"key": "nlm:1", "nlmid": "1", "issns": ["1932-6203"], "screened": 40,
                       "positives": 3, "title": "PLoS One"}
    assert len(fjt.fold_key_groups(groups, all_screened=True)) == 2


# -- the loader's refusals -----------------------------------------------------------------------


def _file(tmp_path, docs, keys=None) -> Path:
    path = tmp_path / "journal_totals_x.jsonl"
    path.write_text("".join(json.dumps(d) + "\n" for d in docs), encoding="utf-8")
    with path.with_suffix(".keys.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["key"])
        writer.writeheader()
        for key in (keys if keys is not None else [d["key"] for d in docs]):
            writer.writerow({"key": key})
    return path


def _doc():
    return fjt.count_journal(_counter(19_722, {"pre": 276, "2020": 19_446}), ROW, AS_OF, "now")[0]


def test_the_loader_accepts_a_complete_current_file(tmp_path):
    assert len(ljt.read_file(_file(tmp_path, [_doc()]), AS_OF)) == 1


def test_the_loader_refuses_a_file_from_an_earlier_cutoff(tmp_path):
    with pytest.raises(ValueError, match="stale"):
        ljt.read_file(_file(tmp_path, [_doc()]), {**AS_OF, "pdate_through": "2026-12-01"})


def test_the_loader_refuses_a_partial_file(tmp_path):
    with pytest.raises(ValueError, match="partial run"):
        ljt.read_file(_file(tmp_path, [_doc()], keys=["nlm:9808944", "nlm:1"]), AS_OF)


def test_the_loader_refuses_a_bad_key_buckets_above_the_total_and_a_stray_field(tmp_path):
    for broken in (dict(_doc(), _id="Bioinformatics", key="Bioinformatics"),
                   dict(_doc(), total=10_000),
                   dict(_doc(), extra=1)):
        with pytest.raises(ValueError):
            ljt.validate_document(broken, AS_OF)


# -- SafeWriter: collection binding, scoped upsert, created-document rollback --------------------


class _UpsertingCollection(FakeCollection):
    def bulk_write(self, ops, ordered=True):
        created = 0
        for op in ops:
            if op._upsert and op._filter["_id"] not in self.docs:
                self.docs[op._filter["_id"]] = {"_id": op._filter["_id"]}
                created += 1
        result = super().bulk_write(ops, ordered)
        result.upserted_count = created
        return result


class _Moros:
    def __init__(self, collection_name, docs=None):
        self.collection_name = collection_name
        self.collection = _UpsertingCollection(docs or {})

    def describe(self):
        return f"fake/dome_observatory.{self.collection_name}"

    def get(self, doc_id, projection=None):
        return self.collection.find_one({"_id": doc_id}, projection)


def test_a_mode_writes_only_its_own_collection():
    with pytest.raises(ValueError, match="only the 'JournalTotals'"):
        SafeWriter(_Moros("Content"), mode="journal_totals")
    with pytest.raises(ValueError, match="only Content"):
        SafeWriter(_Moros("JournalTotals"), mode="citations")
    SafeWriter(_Moros("JournalTotals"), mode="journal_totals")
    SafeWriter(_Moros("Content"), mode="citations")


def test_only_the_totals_mode_may_create_a_document():
    assert mw.UPSERT_MODES == frozenset({"journal_totals"})
    assert not SafeWriter(_Moros("Content"), mode="journal_ids").upsert


def test_a_created_totals_document_rolls_back_to_a_bare_stub(tmp_path):
    existing = {"nlm:1": {"_id": "nlm:1", "key": "nlm:1", "total": 5}}
    moros = _Moros("JournalTotals", existing)
    writer = SafeWriter(moros, mode="journal_totals", run_id="t", dry_run=False, rollback_dir=tmp_path)
    doc = _doc()
    result = writer.apply([("nlm:1", {"total": 6}),
                           (doc["_id"], {f: doc[f] for f in jts.JOURNAL_TOTALS_FIELDS})])
    assert result.upserted == 1
    assert moros.collection.docs["nlm:9808944"]["total"] == 19_722
    assert all(op["filter"]["_id"] for op in moros.collection.ops_seen)

    lines = [json.loads(l) for l in writer.rollback_path.read_text().splitlines()[1:]]
    created = [l for l in lines if l.get("created")]
    assert [l["_id"] for l in created] == ["nlm:9808944"]
    assert set(created[0]["unset"]) == set(jts.JOURNAL_TOTALS_FIELDS)

    replay_rollback(moros, writer.rollback_path, confirm=True)
    assert moros.collection.docs["nlm:9808944"] == {"_id": "nlm:9808944"}
    assert moros.collection.docs["nlm:1"]["total"] == 5


def test_the_new_write_paths_have_no_delete_or_drop():
    for name in ("load_journal_totals.py", "fetch_journal_totals.py", "moros_write.py"):
        tree = ast.parse((Path(__file__).parent / name).read_text(encoding="utf-8"))
        called = {n.func.attr for n in ast.walk(tree)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert not called & {"delete_one", "delete_many", "drop", "replace_one", "drop_collection",
                             "find_one_and_delete", "find_one_and_replace"}, name
