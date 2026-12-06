"""The shape of a `dome_observatory.JournalTotals` document (schema v1.10.0): one journal's whole
Europe PMC output -- every record, AI/ML or not -- counted up to the same cutoff as the corpus, so
the Observatory's Journals page can divide a journal's AI/ML papers by what it actually published.

One document per journal key (`schema.journal_key`, the key `publication_metadata.journal_ids.key`
carries on every Content document of that journal), so the join is exact:

    _id          the journal key, "nlm:<id>" / "issn:<ISSN>" / "essn:<ISSN>"
    key          the same, as a plain field the API can project
    nlmid        the NLM id, or null for a key minted from an ISSN
    issns        every ISSN / eISSN the corpus's documents carry for the key; the count query ORs them
    title        the corpus's most frequent title for the key (display only, never a join key)
    status       "ok" (counted), or "no_issn" (no searchable identifier: total and by_year null)
    total        Europe PMC hitCount for the journal at the cutoff, or null
    by_year      {"pre": n before 2000, "2000": n, ..., "<cutoff year + 1>": n}, PUB_YEAR as the
                 corpus's publication_metadata.year; the parts sum to at most `total`, short by
                 the records Europe PMC gives no publication year (every record is accounted for
                 at fetch)
    query        the exact Europe PMC query `total` came from, for reproduction
    as_of        {ledger_query_sha256, pdate_through, idate_through}: the coverage ledger's cutoff --
                 FIRST_PDATE <= pdate_through AND FIRST_IDATE <= idate_through, the population the
                 corpus was fetched from. Every document in the collection carries the same as_of.
    fetched_at   when the counts were read (UTC ISO-8601)
    schema_version  the release that defined this shape

Written only by moros_pipeline/scripts/load_journal_totals.py (WRITE_MODES["journal_totals"]),
built only by moros_pipeline/scripts/fetch_journal_totals.py. The empty-document template below is
written to ../schema/journal_totals.template.json and checked against the published
`journal-totals.schema.json` by schema/check_alignment.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from schema import SCHEMA_VERSION

JOURNAL_TOTALS_COLLECTION = "JournalTotals"
PRE_BUCKET = "pre"
FIRST_YEAR = 2000
STATUS_OK = "ok"
STATUS_NO_ISSN = "no_issn"

# Every top-level field a JournalTotals document carries. `by_year` and `as_of` are written whole
# (`$set` replaces each), so they are leaves to the writer; `issns` is an array leaf.
JOURNAL_TOTALS_FIELDS = (
    "key", "nlmid", "issns", "title", "status", "total", "by_year", "query", "as_of",
    "fetched_at", "schema_version",
)
AS_OF_FIELDS = ("ledger_query_sha256", "pdate_through", "idate_through")

TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "schema" / "journal_totals.template.json"


def template() -> dict[str, Any]:
    """The empty document, every leaf present. `by_year` is `{}` on purpose: its keys are years,
    not fields, so check_alignment.py sees it as one leaf."""
    return {
        "_id": None,
        "key": None,
        "nlmid": None,
        "issns": [],
        "title": None,
        "status": None,
        "total": None,
        "by_year": {},
        "query": None,
        "as_of": {f: None for f in AS_OF_FIELDS},
        "fetched_at": None,
        "schema_version": SCHEMA_VERSION,
    }


def year_buckets(cutoff_year: int) -> list[str]:
    """`pre`, then every year from 2000 to the cutoff year + 1 (a paper first published in late
    2026 can carry a 2027 issue year; leaving that year out would break the sum check)."""
    return [PRE_BUCKET] + [str(y) for y in range(FIRST_YEAR, cutoff_year + 2)]


def main() -> None:
    TEMPLATE_PATH.write_text(json.dumps(template(), indent=2) + "\n", encoding="utf-8")
    print(f"wrote {TEMPLATE_PATH}")


if __name__ == "__main__":
    main()
