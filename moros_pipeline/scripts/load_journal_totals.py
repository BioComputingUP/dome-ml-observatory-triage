"""Loads `fetch_journal_totals.py` output into `dome_observatory.JournalTotals` -- the third write
path (AGENTS.md rule 2), with the same discipline as the other two.

- **Dry run by default**; `--limit N --confirm` is a real, reversible N-document trial; `--confirm`
  writes.
- **Validated in full before connecting**: every document's shape, key and counts
  (`validate_document`), one `as_of` for the whole file, that `as_of` equal to the coverage ledger's
  cutoff *now* (a file from an earlier cutoff is stale and refused), and every key the fetch set out
  to count present (`<file>.keys.csv`): a run with failures is a partial file and is refused.
- **Through SafeWriter, mode `journal_totals`**: an allowlist of the collection's fields, bound to
  the JournalTotals collection only; `$set` with upsert, because a journal's document is created the
  first time it is counted. The rollback snapshot is taken before the first batch; a created
  document rolls back to a bare `{_id}` stub, which the API ignores. No delete path.
- **One cutoff in the collection**: a journal already in the collection but not in this file (it
  lost its last positive, or its key changed) is rewritten as `status: "not_counted"` with null
  counts at the new `as_of`, so the collection never mixes cutoffs and never serves a stale total.

    python3 load_journal_totals.py --input ../output/journal_totals_<pdate>_<idate>.jsonl
    python3 load_journal_totals.py --input ... --limit 20 --confirm
    python3 load_journal_totals.py --input ... --confirm
    python3 moros_write.py --rollback ../output/rollback/<run_id>.jsonl --confirm   # undo
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from coverage_ledger import CoverageLedger, SearchSpace
from fetch_journal_totals import ledger_cutoff, public_as_of
from moros_client import Moros
from moros_write import JOURNAL_TOTALS_FIELDS, SafeWriter, new_run_id

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "mongo_landscape_export" / "scripts"))
from journal_totals_schema import (  # noqa: E402
    JOURNAL_TOTALS_COLLECTION, STATUS_NO_ISSN, STATUS_OK, year_buckets,
)
from schema import JOURNAL_KEY_PATTERN, SCHEMA_VERSION  # noqa: E402

MODE = "journal_totals"
STATUS_NOT_COUNTED = "not_counted"
SUM_TOLERANCE = 0.002
SUM_SLACK = 2


def validate_document(doc: dict[str, Any], as_of: dict[str, str]) -> None:
    """Raises ValueError naming the first thing wrong with one document."""
    key = doc.get("key")
    if doc.get("_id") != key or not isinstance(key, str) or not re.match(JOURNAL_KEY_PATTERN, key):
        raise ValueError(f"bad key/_id: {doc.get('_id')!r} / {key!r}")
    if set(doc) - {"_id"} != set(JOURNAL_TOTALS_FIELDS):
        raise ValueError(f"{key}: fields {sorted(set(doc) - {'_id'})} are not the collection's "
                         f"{sorted(JOURNAL_TOTALS_FIELDS)}")
    if doc["as_of"] != as_of:
        raise ValueError(f"{key}: as_of {doc['as_of']} is not the file's {as_of}")
    if doc["schema_version"] != SCHEMA_VERSION:
        raise ValueError(f"{key}: schema_version {doc['schema_version']} is not {SCHEMA_VERSION}")
    if doc["status"] == STATUS_NO_ISSN:
        if doc["total"] is not None or doc["by_year"] is not None or doc["issns"]:
            raise ValueError(f"{key}: no_issn must carry no ISSNs and null counts")
        return
    if doc["status"] != STATUS_OK:
        raise ValueError(f"{key}: status {doc['status']!r}")
    total, by_year = doc["total"], doc["by_year"]
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise ValueError(f"{key}: total {total!r} is not a count")
    expected = year_buckets(int(as_of["pdate_through"][:4]))
    if not isinstance(by_year, dict) or list(by_year) != expected:
        raise ValueError(f"{key}: by_year buckets {list(by_year or {})} are not {expected}")
    if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in by_year.values()):
        raise ValueError(f"{key}: a by_year value is not a count")
    parts = sum(by_year.values())
    # Below the total by the records with no publication year; above it only by the drift between
    # Europe PMC calls that the fetch allows (records indexed while the journal was being counted).
    if parts > total + max(SUM_SLACK, total * SUM_TOLERANCE):
        raise ValueError(f"{key}: by_year sums to {parts}, more than the total {total}")
    if not doc["issns"] or not doc["query"]:
        raise ValueError(f"{key}: a counted journal needs its ISSNs and query")


def read_file(path: Path, ledger_as_of: dict[str, str]) -> list[dict[str, Any]]:
    docs = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not docs:
        raise ValueError(f"{path} is empty")
    as_of = docs[0]["as_of"]
    if as_of != ledger_as_of:
        raise ValueError(f"{path.name} was counted at {as_of}; the ledger's cutoff is now "
                         f"{ledger_as_of}. It is stale: re-run fetch_journal_totals.py")
    seen: set[str] = set()
    for doc in docs:
        validate_document(doc, as_of)
        if doc["key"] in seen:
            raise ValueError(f"{doc['key']} appears twice")
        seen.add(doc["key"])
    keys_csv = path.with_suffix(".keys.csv")
    if not keys_csv.exists():
        raise ValueError(f"{keys_csv.name} is missing: cannot tell whether the file is complete")
    with keys_csv.open(newline="", encoding="utf-8") as f:
        wanted = {row["key"] for row in csv.DictReader(f)}
    missing = sorted(wanted - seen)
    if missing:
        raise ValueError(f"{len(missing):,} journal(s) the fetch set out to count are not in the "
                         f"file (e.g. {missing[:3]}): a partial run. Re-run fetch_journal_totals.py")
    return docs


def not_counted(key: str, as_of: dict[str, str], now: str) -> dict[str, Any]:
    """The update for a journal the collection holds but this cutoff did not count."""
    return {"status": STATUS_NOT_COUNTED, "total": None, "by_year": None, "query": None,
            "as_of": as_of, "fetched_at": now, "schema_version": SCHEMA_VERSION}


def run(input_path: Path, confirm: bool, limit: int | None) -> None:
    run_id = new_run_id("load_journal_totals")
    as_of = public_as_of(ledger_cutoff(SearchSpace.load(), CoverageLedger()))
    try:
        docs = read_file(input_path, as_of)
    except (ValueError, KeyError) as exc:
        raise SystemExit(f"[{run_id}] refusing to load {input_path.name}, nothing written: {exc}")
    counted = sum(1 for d in docs if d["status"] == STATUS_OK)
    print(f"[{run_id}] {input_path.name}: {len(docs):,} journals ({counted:,} counted, "
          f"{len(docs) - counted:,} without an ISSN) at {as_of}")

    updates = [(d["_id"], {f: d[f] for f in JOURNAL_TOTALS_FIELDS}) for d in docs]
    with Moros.from_env(collection=JOURNAL_TOTALS_COLLECTION) as moros:
        writer = SafeWriter(moros, mode=MODE, run_id=run_id, dry_run=not confirm)
        file_keys = {d["key"] for d in docs}
        held = [d["_id"] for d in moros.collection.find({}, {"_id": 1})]
        dropped = sorted(k for k in held if k not in file_keys)
        now = datetime.now(timezone.utc).isoformat()
        updates += [(k, not_counted(k, as_of, now)) for k in dropped]
        print(f"[{run_id}] collection holds {len(held):,}; {len(dropped):,} not in this file -> "
              f"status '{STATUS_NOT_COUNTED}'")
        if limit is not None:
            updates = updates[:limit]
        result = writer.apply(updates, total=len(updates))
        writer.write_report({"input": str(input_path), "as_of": as_of, "journals": len(docs),
                             "counted": counted, "not_counted": len(dropped), "limit": limit,
                             "result": result.as_dict()})
        if confirm:
            n = moros.count({"as_of": as_of})
            print(f"[{run_id}] JournalTotals now: {moros.count():,} documents, {n:,} at this cutoff")
        if confirm and result.errors:
            raise SystemExit(f"[{run_id}] {len(result.errors)} batch error(s) -- see the report; "
                             f"re-running is safe")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", type=Path, required=True,
                        help="output/journal_totals_<pdate>_<idate>.jsonl from fetch_journal_totals.py")
    parser.add_argument("--confirm", action="store_true", help="Actually write. Off by default.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Write only the first N journals -- a real, reversible trial.")
    args = parser.parse_args()
    run(args.input, args.confirm, args.limit)


if __name__ == "__main__":
    main()
