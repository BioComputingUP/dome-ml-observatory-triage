"""Tests for the v1.10.0 migration: the version plus a null publication_metadata.journal_ids group,
its allowlist, its inverse (refused once journal keys have landed) and its pre-flight."""

from __future__ import annotations

import json

import pytest

import migrate_v1_10_0 as mig
import moros_write as mw

LEAVES = {f"publication_metadata.journal_ids.{f}"
          for f in ("key", "nlmid", "issn", "essn", "iso_abbreviation")}


class _FakeMoros:
    def __init__(self, histogram=None, counts=None):
        self._histogram = histogram or {}
        self._counts = counts or {}

    def histogram(self, field):
        return self._histogram

    def count(self, query):
        return self._counts.get(json.dumps(query), 0)

    def describe(self):
        return "fake"


def test_the_migration_sets_the_version_and_a_null_journal_ids_group_within_its_allowlist():
    assert (mig.MODE, mig.FROM_VERSIONS, mig.TO_VERSION) == ("migrate_v1_10_0", ("1.9.2",), "1.10.0")
    assert mig.FORWARD_SET == {"schema_version": "1.10.0", **{leaf: None for leaf in LEAVES}}
    assert mw.WRITE_MODES["migrate_v1_10_0"] == frozenset({"schema_version", *LEAVES})
    assert "migrate_v1_10_0" not in mw.STAMPS_RECORD_MODIFIED
    writer = mw.SafeWriter(_FakeMoros(), mode=mig.MODE, run_id="t")
    writer.validate(mig.FORWARD_SET)
    writer.validate(mig.REVERSE_SET)


def test_reverse_restores_the_version_and_removes_the_group():
    assert mig.reverse_update() == {"$set": {"schema_version": "1.9.2"},
                                    "$unset": {"publication_metadata.journal_ids": ""}}
    mig.reverse_preflight(_FakeMoros())


def test_reverse_is_refused_once_journal_keys_have_landed():
    for marker in mig.POPULATED_MARKERS:
        with pytest.raises(SystemExit, match="refusing to reverse"):
            mig.reverse_preflight(_FakeMoros(counts={json.dumps(marker): 1}))


def test_preflight_refuses_an_unknown_version_and_finishes_a_mixed_state(capsys):
    with pytest.raises(SystemExit, match="refusing to migrate"):
        mig.preflight(_FakeMoros(histogram={"1.9.1": 5}))
    stats = mig.preflight(_FakeMoros(histogram={"1.9.2": 2, "1.10.0": 3}))
    assert (stats["at_from"], stats["at_to"]) == (2, 3)
    assert "mixed state" in capsys.readouterr().out


def test_the_journal_ids_mode_writes_exactly_the_five_leaves_and_never_the_title():
    allowed = mw.WRITE_MODES["journal_ids"]
    assert allowed == frozenset({"schema_version", *LEAVES})
    assert "publication_metadata.journal" not in allowed
    assert "journal_ids" not in mw.STAMPS_RECORD_MODIFIED
