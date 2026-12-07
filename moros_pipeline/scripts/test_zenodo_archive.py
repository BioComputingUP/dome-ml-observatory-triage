"""Hermetic tests for the Zenodo archive (scripts/zenodo_archive.py) -- no network, no server.

Why these exist: the archive publishes a citable, permanent version. What it must never get wrong is
access (a placeholder `restricted` record silently hiding a release forever, or an embargo that
never lapses), the change check that stops a pointless version, and the export's integrity, which
the sidecar's hashes promise.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import zenodo_archive as za  # noqa: E402

TODAY = date(2026, 9, 25)


# -- access -----------------------------------------------------------------------------------------


def test_the_placeholder_restricted_state_is_never_inherited_silently():
    with pytest.raises(SystemExit, match="--embargo-until"):
        za.access_fields({"access_right": "restricted"}, None, False, TODAY)


def test_an_explicit_embargo_sets_the_date():
    assert za.access_fields({"access_right": "restricted"}, date(2026, 10, 25), False, TODAY) == {
        "access_right": "embargoed", "embargo_date": "2026-10-25"}


def test_an_embargo_in_the_past_is_refused():
    with pytest.raises(SystemExit, match="not in the future"):
        za.access_fields({}, date(2026, 9, 1), False, TODAY)


def test_a_running_embargo_is_inherited_and_a_lapsed_one_becomes_open():
    running = {"access_right": "embargoed", "embargo_date": "2026-10-25"}
    lapsed = {"access_right": "embargoed", "embargo_date": "2026-09-01"}
    assert za.access_fields(running, None, False, TODAY)["embargo_date"] == "2026-10-25"
    assert za.access_fields(lapsed, None, False, TODAY) == {"access_right": "open"}


def test_open_stays_open():
    assert za.access_fields({"access_right": "open"}, None, False, TODAY) == {"access_right": "open"}


class _Drafts:
    """A Zenodo holding one unpublished version draft, recording what was sent to it."""

    def __init__(self, keeps_access=True):
        self.keeps_access = keeps_access
        self.sent, self.published = [], False
        self.draft = {"id": 24908983, "submitted": False, "conceptrecid": "22259905",
                      "files": [{"filename": "archive-metadata.json"}, {"filename": "corpus.jsonl.gz"}],
                      "metadata": {"title": "DOME Observatory", "access_right": "open",
                                   "doi": "10.5281/zenodo.24908983",
                                   "prereserve_doi": {"doi": "10.5281/zenodo.24908983", "recid": 24908983},
                                   "creators": [{"name": "A", "affiliation": None, "orcid": "0000"}]}}

    def deposition(self, _id):
        return self.draft

    def set_metadata(self, _draft, metadata):
        self.sent.append(metadata)
        if self.keeps_access:
            self.draft = {**self.draft, "metadata": {**self.draft["metadata"], **metadata}}

    def publish(self, draft):
        self.published = True
        return {"id": draft["id"], "doi": "10.5281/zenodo.24908983", "metadata": draft["metadata"]}


EMBARGO = {"access_right": "embargoed", "embargo_date": "2027-01-06"}


def test_publishing_a_draft_with_an_embargo_sets_it_first_and_reads_it_back(capsys):
    zen = _Drafts()
    za.publish_draft(zen, 24908983, "22259905", EMBARGO)
    sent = zen.sent[0]
    assert sent["access_right"] == "embargoed" and sent["embargo_date"] == "2027-01-06"
    assert "doi" not in sent and "prereserve_doi" not in sent
    assert sent["creators"] == [{"name": "A", "orcid": "0000"}]  # the API refuses a null it was sent
    assert zen.published and "embargoed until 2027-01-06" in capsys.readouterr().out


def test_a_draft_that_does_not_take_the_embargo_is_not_published():
    zen = _Drafts(keeps_access=False)
    with pytest.raises(SystemExit, match="not published"):
        za.publish_draft(zen, 24908983, "22259905", EMBARGO)
    assert not zen.published


def test_publishing_a_draft_without_access_flags_leaves_its_metadata_alone():
    zen = _Drafts()
    za.publish_draft(zen, 24908983, "22259905")
    assert zen.sent == [] and zen.published


# -- the change check ------------------------------------------------------------------------------


AS_OF = {"ledger_query_sha256": "10a6", "pdate_through": "2026-09-10", "idate_through": "2026-09-15"}
LIVE = {"record_count": 876_324, "schema_version": "1.10.0",
        "last_classification": "2026-09-15T23:21:27+00:00", "last_enrichment": "2026-12-06T01:04:00+00:00",
        "journal_totals": {"journals": 8_136, "as_of": AS_OF}}


def test_nothing_archived_yet_counts_as_changed():
    assert not za.unchanged(LIVE, None)


def test_identical_figures_are_unchanged_and_any_difference_is_not():
    assert za.unchanged(LIVE, dict(LIVE, exported_at="anything"))
    for key in za.CHANGE_KEYS:
        assert not za.unchanged(LIVE, dict(LIVE, **{key: "different"}))


def test_a_version_archived_before_journal_totals_existed_reads_as_changed():
    """The 2026-09-25 sidecar has no `journal_totals` key: the first run after schema 1.10.0 must
    archive, not stop as unchanged."""
    before = {k: v for k, v in LIVE.items() if k != "journal_totals"}
    assert not za.unchanged(LIVE, before)


def test_a_recount_of_the_journal_totals_alone_is_a_change():
    later = dict(AS_OF, pdate_through="2026-11-10")
    assert not za.unchanged(LIVE, dict(LIVE, journal_totals={"journals": 8_136, "as_of": later}))


# -- the version's metadata ------------------------------------------------------------------------


FIG = {**LIVE, "version": "2026-09-25",
       "classification_counts": {"positive": 367_348, "negative": 502_002, "undeterminable": 6_974}}
CURRENT = {"title": "DOME Observatory", "doi": "10.5281/zenodo.22259906", "access_right": "restricted",
           "creators": [{"name": "Farrell, Gavin", "affiliation": None}], "license": "cc-by-4.0",
           "upload_type": "dataset", "publication_date": "2026-09-02"}


def test_a_version_changes_only_what_a_release_changes():
    meta = za.version_metadata(CURRENT, FIG, {"access_right": "open"}, "schema.json")
    assert meta["version"] == meta["publication_date"] == "2026-09-25"
    assert meta["title"] == "DOME Observatory" and meta["license"] == "cc-by-4.0"
    assert "doi" not in meta  # the new version reserves its own
    assert meta["creators"] == [{"name": "Farrell, Gavin"}]  # a null the API would refuse, dropped
    assert "876,324 publications" in meta["description"]
    assert "not individually curator-reviewed" in meta["description"]


def test_the_links_back_are_not_duplicated_by_a_second_release():
    first = za.version_metadata(CURRENT, FIG, {"access_right": "open"}, "schema.json")
    second = za.version_metadata(first, FIG, {"access_right": "open"}, "schema.json")
    identifiers = [r["identifier"] for r in second["related_identifiers"]]
    assert len(identifiers) == len(set(identifiers)) == 2


# -- the export ------------------------------------------------------------------------------------


class _Collection:
    def __init__(self, docs):
        self.docs = docs
        self.kwargs = {}

    def find(self, query, **kwargs):
        self.kwargs = kwargs
        return iter(self.docs)


class _Moros:
    def __init__(self, docs):
        self.collection = _Collection(docs)


def test_the_export_is_one_record_per_line_in_id_order_and_its_hashes_are_true(tmp_path):
    docs = [{"_id": "a", "title": "Ångström"}, {"_id": "b", "n": 1}]
    moros = _Moros(docs)
    out = tmp_path / "corpus.jsonl.gz"
    result = za.export(moros, out, None)

    assert moros.collection.kwargs["sort"] == [("_id", 1)]
    raw = gzip.decompress(out.read_bytes())
    assert [json.loads(line) for line in raw.decode().splitlines()] == docs
    assert result["records"] == 2
    assert result["uncompressed_sha256"] == hashlib.sha256(raw).hexdigest()
    assert result["sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    assert result["md5"] == za.file_digest(out)["md5"]


def test_the_corpus_export_asks_the_server_to_leave_the_withheld_fields_out(tmp_path):
    # enrichment_history is internal provenance: the API never serves it, and the first archive
    # written after it existed carried it on every record until the draft was checked (2026-12-06).
    moros = _Moros([{"_id": "a"}])
    za.export(moros, tmp_path / "corpus.jsonl.gz", None, za.WITHHELD_FIELDS)
    assert "enrichment_history" in za.WITHHELD_FIELDS
    assert moros.collection.kwargs["projection"] == {field: 0 for field in za.WITHHELD_FIELDS}


def test_an_export_with_nothing_withheld_sends_no_projection(tmp_path):
    # The journal totals are published whole. An empty projection document would mean the same to
    # the server; None says it plainly.
    moros = _Moros([{"_id": "a"}])
    za.export(moros, tmp_path / "totals.jsonl.gz", None)
    assert moros.collection.kwargs["projection"] is None


def test_the_description_says_which_fields_the_records_leave_out():
    text = za.description({"version": "2026-12-06", "record_count": 1, "schema_version": "1.10.0",
                           "classification_counts": {"positive": 1}}, "schema.json")
    assert "without " + ", ".join(f"<code>{field}</code>" for field in za.WITHHELD_FIELDS) in text


def test_the_same_corpus_always_produces_the_same_bytes(tmp_path):
    docs = [{"_id": "a"}]
    one, two = tmp_path / "1.gz", tmp_path / "2.gz"
    za.export(_Moros(docs), one, None)
    za.export(_Moros(docs), two, None)
    assert one.read_bytes() == two.read_bytes()  # mtime 0: no timestamp in the gzip header


# -- reading the latest version's sidecar ----------------------------------------------------------


class _Resp:
    def __init__(self, status: int, payload: dict | None = None) -> None:
        self.status_code, self._payload, self.ok, self.text = status, payload, status < 400, ""

    def json(self) -> dict:
        return self._payload


class _Session:
    def __init__(self, resp: _Resp) -> None:
        self.resp, self.urls, self.headers = resp, [], {}

    def get(self, url, **kwargs):
        self.urls.append(url)
        return self.resp


def _zenodo(resp: _Resp) -> za.Zenodo:
    zen = za.Zenodo("https://zenodo.org", "t")
    zen.session = _Session(resp)
    return zen


def test_the_sidecar_is_read_from_the_published_record_not_a_file_list():
    # The version listing returns no files, and a published deposition's download links point at
    # its gone draft: reading either made every run look like the first (2026-09-25).
    zen = _zenodo(_Resp(200, {"record_count": 876_324}))
    assert zen.read_sidecar({"id": 22967974, "files": []}) == {"record_count": 876_324}
    assert zen.session.urls == ["https://zenodo.org/api/records/22967974/files/archive-metadata.json/content"]


def test_a_version_without_a_sidecar_reads_as_none():
    assert _zenodo(_Resp(404)).read_sidecar({"id": 22259906}) is None


# -- the journal totals and the schema release -------------------------------------------------------


class _Totals:
    """Stands in for the JournalTotals collection: a count and the `$group` on `as_of`."""

    def __init__(self, cutoffs: dict):
        self.cutoffs = cutoffs  # as_of (as a tuple of items) -> how many journals carry it

    def count_documents(self, query):
        return sum(self.cutoffs.values())

    def aggregate(self, pipeline):
        assert pipeline == [{"$group": {"_id": "$as_of"}}]
        return iter([{"_id": dict(key)} for key in self.cutoffs])


def _totals(cutoffs: dict):
    moros = _Moros([])
    moros.collection = _Totals(cutoffs)
    return moros


def test_an_empty_journal_totals_collection_is_simply_absent_from_the_archive():
    assert za.journal_totals_figures(_totals({})) is None


def test_the_journal_totals_are_described_by_their_count_and_their_one_cutoff():
    figures = za.journal_totals_figures(_totals({tuple(AS_OF.items()): 8_136}))
    assert figures == {"journals": 8_136, "as_of": AS_OF}


def test_mixed_cutoffs_stop_the_archive():
    """Two cutoffs means a recount is half loaded: the file would mix two denominators."""
    older = tuple(dict(AS_OF, pdate_through="2026-07-01").items())
    with pytest.raises(SystemExit, match="2 cutoffs"):
        za.journal_totals_figures(_totals({tuple(AS_OF.items()): 8_000, older: 136}))


def _release(tmp_path: Path, journal_totals: bool = True) -> Path:
    release = tmp_path / "v1.10.0"
    (release / "vocab").mkdir(parents=True)
    (release / "ai-ml-landscape.schema.json").write_text('{"title": "record"}')
    (release / "ai-ml-landscape.example.json").write_text('{"_id": "example"}')
    if journal_totals:
        (release / "journal-totals.schema.json").write_text('{"title": "totals"}')
    for name in ("domain", "data-resources"):
        (release / "vocab" / f"{name}.json").write_text(json.dumps({"vocab": name}))
    return release


def test_the_release_is_copied_flat_and_versioned_without_the_example(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    files = za.release_files(_release(tmp_path), "1.10.0", out)

    assert {role: path.name for role, path in files.items()} == {
        "schema": "ai-ml-landscape.schema.v1.10.0.json",
        "journal_totals_schema": "journal-totals.schema.v1.10.0.json",
        "vocab:data-resources": "vocab-data-resources.v1.10.0.json",
        "vocab:domain": "vocab-domain.v1.10.0.json",
    }
    assert sorted(p.name for p in out.iterdir()) == sorted(p.name for p in files.values())
    assert json.loads(files["vocab:domain"].read_text()) == {"vocab": "domain"}  # bytes carried, not rewritten


def test_a_release_from_before_journal_totals_has_no_such_schema(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    assert "journal_totals_schema" not in za.release_files(_release(tmp_path, journal_totals=False), "1.9.2", out)


def test_a_missing_release_stops_before_anything_is_written(tmp_path):
    with pytest.raises(SystemExit, match="DOME_OBSERVATORY_DIR"):
        za.release_files(tmp_path / "v9.9.9", "9.9.9", tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_the_description_names_the_journal_totals_and_vocabularies_only_when_they_are_there():
    with_totals = za.description(FIG, "schema.json", "totals.jsonl.gz", 4)
    assert "8,136 journals" in with_totals and "published to 2026-09-10" in with_totals
    assert "The 4 <code>vocab-*.json</code> files" in with_totals

    corpus_only = za.description({**FIG, "journal_totals": None}, "schema.json")
    assert "journal" not in corpus_only and "vocab-" not in corpus_only
