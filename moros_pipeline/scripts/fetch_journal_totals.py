"""Counts each journal's whole Europe PMC output -- every record, AI/ML or not -- up to the corpus's
own cutoff, the denominator the Observatory's Journals page normalises AI/ML counts by (schema
v1.10.0, the JournalTotals collection; shape in mongo_landscape_export/scripts/journal_totals_schema.py).

**Aligned by construction.** The cutoff is never typed: it is read off the coverage ledger, the
record of what was fetched -- `FIRST_PDATE <= pdate_through` (the end of the latest fetched window)
and `FIRST_IDATE <= idate_through` (`CoverageLedger.indexed_through`), the population the corpus was
drawn from. The ledger's `loaded_to_moros` is not maintained after a batch load (only the adopted
pre-existing years carry it), so whether that window reached moros is asked of moros itself, the
authority for what was loaded (AGENTS.md rule 6): the documents moros holds for the window's year
must be at least LOADED_RATIO of what the window fetched. A fetched-but-unloaded batch is refused --
the totals would run ahead of the corpus they divide.

**Keys.** Read-only from moros: every `publication_metadata.journal_ids.key` with at least one
positive (`--all-screened` for every key), with the ISSNs its documents carry and its most frequent
title. A key whose documents carry no ISSN is written with `status: "no_issn"` and null counts:
Europe PMC's search has no NLM-id field, and a title search would count the wrong journal.

**Counts.** Per journal, the query `(ISSN:"a" OR ISSN:"b") AND <cutoff>` (ISSN matches print and
electronic alike, verified live 2026-12-06). Its hitCount is the total. The year buckets are `pre`
(before 2000), then 2000 .. cutoff year + 1, filled in one of two ways:
- **Paged:** a journal of at most PAGE_MAX_TOTAL records is paged through, PAGE_SIZE at a time, and
  each record's `pubYear` is tallied. The first page carries the hitCount.
- **Per bucket:** a larger journal gets one `PUB_YEAR` hitCount per bucket.
A page and a count call cost about the same, measured 2026-12-06 at 6-16 s each with Europe PMC under
load, and the median journal has ~2,400 records: ~3 calls instead of 30.
**Records without a year.** Europe PMC holds records with no publication year at all. Measured
2026-12-06: 364 of the Spartan Medical Research Journal's 542, new PMC deposits. They count in
`total` and in no bucket, as the corpus, which takes its year from `pubYear` alone, leaves them out
of every year too. So the buckets sum to at most the total; the gap is the yearless records.

**The completeness checks**, against Europe PMC's own counts:
- *Paged:* every record of the hitCount came back.
- *Per bucket:* the buckets sum to the hitCount of `<query> AND PUB_YEAR:[1000 TO 9999]` (one more call).
Both use SUM_TOLERANCE. A journal that fails is refused and re-asked on the next run, never written
short (the 2026-09-03 lesson: compare with Europe PMC's own count, do not trust a run that "finished").

Resumable: one JSON line per journal in `output/journal_totals_<pdate>_<idate>.jsonl`; keys already
there are skipped, so re-running the same command retries only what failed. A new cutoff is a new
file. Free; no key, no balance.

    python3 fetch_journal_totals.py --check            # the cutoff, and whether moros's totals are current
    python3 fetch_journal_totals.py --limit 20         # smoke: 20 journals, prints calls/s
    python3 fetch_journal_totals.py                    # every journal with a positive
    python3 load_journal_totals.py --input <the file>  # then load (dry run first)
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from tqdm import tqdm

from coverage_ledger import CoverageLedger, SearchSpace
from fetch_citations import EPMC_SEARCH_URL, _session
from moros_client import LONG_MAX_TIME_MS, Moros

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "mongo_landscape_export" / "scripts"))
from journal_totals_schema import (  # noqa: E402
    FIRST_YEAR, JOURNAL_TOTALS_COLLECTION, PRE_BUCKET, STATUS_NO_ISSN, STATUS_OK, year_buckets,
)
from schema import SCHEMA_VERSION  # noqa: E402

THIS_DIR = Path(__file__).resolve().parent
FOLDER_DIR = THIS_DIR.parent
OUTPUT_DIR = FOLDER_DIR / "output"
KEY_PATH = "publication_metadata.journal_ids.key"

# moros must hold at least this share of what the latest window fetched for that year. Measured
# 2026-12-06: 192,341 documents for 2026 against 191,536 fetched (1.004) after the load; before a
# load the previous batch's level reads ~0.78, so the gap is wide.
LOADED_RATIO = 0.97
# A journal's records must all be accounted for within this share (and at most SUM_SLACK records): the same
# 0.2% check_complete() allows a fetched window.
SUM_TOLERANCE = 0.002
SUM_SLACK = 2
MAX_ISSNS = 8
DEFAULT_MAX_WORKERS = 48
REQUEST_TIMEOUT = 180  # a PUB_YEAR count over Nature's 143k records took over a minute, measured
PAGE_SIZE = 1000
# Up to here a journal is paged (at most 10 pages, one after another); above it, its ~30 counts run in
# parallel and finish sooner. At 22,000 records, paging also came back ~1% short on 2026-12-06.
PAGE_MAX_TOTAL = 10_000


# -- the cutoff ---------------------------------------------------------------------------------


def ledger_cutoff(space: SearchSpace, ledger: CoverageLedger) -> dict[str, Any]:
    """The as_of every document of this run carries, read off the ledger only."""
    item = ledger.entry(space)
    windows = [w for w in (item or {}).get("windows", []) if w.get("fetched_at")]
    indexed = ledger.indexed_through(space)
    if not windows or indexed is None:
        raise SystemExit(f"the coverage ledger has no fetched window for query "
                         f"{space.sha256()[:12]} -- nothing to align the totals with")
    latest = max(windows, key=lambda w: (w["to"], w["fetched_at"]))
    return {
        "ledger_query_sha256": space.sha256(),
        "pdate_through": latest["to"],
        "idate_through": indexed,
        "_latest_window": {"from": latest["from"], "to": latest["to"],
                           "fetched": int(latest.get("fetched") or 0)},
    }


def public_as_of(cutoff: dict[str, Any]) -> dict[str, str]:
    return {k: v for k, v in cutoff.items() if not k.startswith("_")}


def check_loaded(moros: Moros, cutoff: dict[str, Any]) -> dict[str, Any]:
    """Refuses unless moros holds the latest fetched window's year (rule 6: moros knows what was
    loaded). Returns the figures for the report."""
    window = cutoff["_latest_window"]
    year = int(window["to"][:4])
    held = moros.count({"publication_metadata.year": year})
    fetched = window["fetched"]
    ratio = held / fetched if fetched else 1.0
    print(f"latest fetched window {window['from']}..{window['to']}: {fetched:,} fetched; moros "
          f"holds {held:,} documents for {year} ({ratio:.3f})")
    if fetched and ratio < LOADED_RATIO:
        raise SystemExit(
            f"refusing: moros holds {held:,} documents for {year} against {fetched:,} fetched "
            f"({ratio:.3f} < {LOADED_RATIO}). That batch is fetched but not loaded -- load it "
            f"(moros-write, section A) first, or the totals would run ahead of the corpus.")
    return {"year": year, "held": held, "fetched": fetched, "ratio": round(ratio, 4)}


def cutoff_clause(as_of: dict[str, str]) -> str:
    return (f"FIRST_PDATE:[1900-01-01 TO {as_of['pdate_through']}] AND "
            f"FIRST_IDATE:[1900-01-01 TO {as_of['idate_through']}]")


def journal_query(issns: list[str], as_of: dict[str, str]) -> str:
    ors = " OR ".join(f'ISSN:"{issn}"' for issn in issns)
    return f"({ors}) AND {cutoff_clause(as_of)}"


def dated_query(base: str) -> str:
    """The journal's records that carry a publication year at all."""
    return f"{base} AND PUB_YEAR:[1000 TO 9999]"


def _off(parts: int, whole: int) -> bool:
    return abs(parts - whole) > max(SUM_SLACK, whole * SUM_TOLERANCE)


def bucket_query(base: str, bucket: str) -> str:
    if bucket == PRE_BUCKET:
        return f"{base} AND PUB_YEAR:[1000 TO 1999]"
    return f"{base} AND PUB_YEAR:{bucket}"


# -- the keys -----------------------------------------------------------------------------------


def export_keys(moros: Moros, all_screened: bool) -> list[dict[str, Any]]:
    """One row per journal key: its ISSNs, its most frequent title, and how many corpus documents
    (screened) and positives it holds. Read-only; one aggregation."""
    pipeline = [
        {"$match": {KEY_PATH: {"$nin": [None, ""]}}},
        {"$group": {
            "_id": {"k": f"${KEY_PATH}", "t": "$publication_metadata.journal"},
            "n": {"$sum": 1},
            "pos": {"$sum": {"$cond": [{"$eq": ["$llm_classification.classification", "positive"]}, 1, 0]}},
            "nlmid": {"$first": "$publication_metadata.journal_ids.nlmid"},
            "issn": {"$addToSet": "$publication_metadata.journal_ids.issn"},
            "essn": {"$addToSet": "$publication_metadata.journal_ids.essn"},
        }},
    ]
    groups = moros.collection.aggregate(pipeline, maxTimeMS=LONG_MAX_TIME_MS * 5, allowDiskUse=True)
    return fold_key_groups(groups, all_screened)


def fold_key_groups(groups, all_screened: bool) -> list[dict[str, Any]]:
    keys: dict[str, dict[str, Any]] = {}
    titles: dict[str, Counter] = {}
    for g in groups:
        key = g["_id"]["k"]
        row = keys.setdefault(key, {"key": key, "nlmid": None, "issns": set(), "screened": 0,
                                    "positives": 0})
        row["screened"] += g["n"]
        row["positives"] += g["pos"]
        row["nlmid"] = row["nlmid"] or g.get("nlmid")
        row["issns"] |= {i for i in (g.get("issn") or []) + (g.get("essn") or []) if i}
        if g["_id"].get("t"):
            titles.setdefault(key, Counter())[g["_id"]["t"]] += g["n"]
    out = []
    for key, row in sorted(keys.items()):
        if not all_screened and row["positives"] == 0:
            continue
        # Most frequent title; ties broken alphabetically so the choice is stable run to run.
        ranked = sorted((titles.get(key) or Counter()).items(), key=lambda kv: (-kv[1], kv[0]))
        row["title"] = ranked[0][0] if ranked else None
        row["issns"] = sorted(row["issns"])[:MAX_ISSNS]
        out.append(row)
    return out


# -- the counts ---------------------------------------------------------------------------------


def epmc_count(session, query: str) -> int:
    resp = session.get(EPMC_SEARCH_URL, params={"query": query, "pageSize": 1, "format": "json",
                                                "resultType": "idlist"}, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return int(resp.json().get("hitCount", 0))


def epmc_pub_years(session, query: str, max_total: int) -> tuple[int, list[str] | None, int]:
    """(hitCount, every record's pubYear, calls), paging with a cursor. When hitCount exceeds
    max_total the paging stops after the first page and the years are None."""
    cursor, years, calls, total = "*", [], 0, 0
    while True:
        resp = session.get(EPMC_SEARCH_URL, params={
            "query": query, "pageSize": PAGE_SIZE, "format": "json", "resultType": "lite",
            "cursorMark": cursor}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        body = resp.json()
        calls += 1
        if calls == 1:
            total = int(body.get("hitCount", 0))
            if total > max_total:
                return total, None, calls
        results = body.get("resultList", {}).get("result", [])
        years.extend(str(r.get("pubYear") or "") for r in results)
        nxt = body.get("nextCursorMark")
        if not results or not nxt or nxt == cursor or len(years) >= total:
            return total, years, calls
        cursor = nxt


def tally_years(years: list[str], buckets: list[str]) -> dict[str, int]:
    """Records per bucket. A missing or out-of-range year is left out, as a PUB_YEAR count would;
    the sum check then catches it if it is more than a stray record."""
    by_year = {b: 0 for b in buckets}
    for year in years:
        if not year.isdigit():
            continue
        bucket = PRE_BUCKET if int(year) < FIRST_YEAR else year
        if bucket in by_year:
            by_year[bucket] += 1
    return by_year


class SumMismatch(Exception):
    pass


Pager = Callable[[str, int], "tuple[int, list[str] | None, int]"]


def count_journal(count: Callable[[str], int], row: dict[str, Any], as_of: dict[str, str],
                  fetched_at: str, pager: Pager | None = None) -> tuple[dict[str, Any], int]:
    """One JournalTotals document for one key, and the number of Europe PMC calls it took. With
    `pager`, a journal of at most PAGE_MAX_TOTAL records is paged and tallied instead of counted
    bucket by bucket."""
    doc: dict[str, Any] = {
        "_id": row["key"], "key": row["key"], "nlmid": row.get("nlmid"),
        "issns": list(row["issns"]), "title": row.get("title"),
        "status": STATUS_NO_ISSN, "total": None, "by_year": None, "query": None,
        "as_of": as_of, "fetched_at": fetched_at, "schema_version": SCHEMA_VERSION,
    }
    if not row["issns"]:
        return doc, 0
    base = journal_query(row["issns"], as_of)
    buckets = year_buckets(int(as_of["pdate_through"][:4]))
    years = None
    if pager is not None:
        total, years, calls = pager(base, PAGE_MAX_TOTAL)
    else:
        total, calls = count(base), 1
    if total == 0:
        by_year = {b: 0 for b in buckets}
    elif years is not None:
        if _off(len(years), total):
            raise SumMismatch(f"{row['key']}: paging returned {len(years):,} records, total is {total:,}")
        by_year = tally_years(years, buckets)
    else:
        # In parallel: a large journal's ~30 calls one after another took ~25 minutes with Europe
        # PMC at ~45 s a call (2026-12-06), so the last few journals held up the whole run.
        queries = [bucket_query(base, b) for b in buckets] + [dated_query(base)]
        with ThreadPoolExecutor(max_workers=len(queries)) as pool:
            answers = list(pool.map(count, queries))
        calls += len(queries)
        by_year = dict(zip(buckets, answers[:-1]))
        dated = answers[-1]
        parts = sum(by_year.values())
        if dated > total + SUM_SLACK or _off(parts, dated):
            raise SumMismatch(f"{row['key']}: year buckets sum to {parts:,}; {dated:,} of "
                              f"{total:,} records carry a year")
    doc.update({"status": STATUS_OK, "total": total, "by_year": by_year, "query": base})
    return doc, calls


# -- the run ------------------------------------------------------------------------------------


def default_output(as_of: dict[str, str]) -> Path:
    return OUTPUT_DIR / f"journal_totals_{as_of['pdate_through']}_{as_of['idate_through']}.jsonl"


def already_done(path: Path, as_of: dict[str, str]) -> set[str]:
    done: set[str] = set()
    if not path.exists():
        return done
    with path.open(encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            doc = json.loads(line)
            if doc.get("as_of") != as_of:
                raise SystemExit(f"{path} holds a document at another cutoff ({doc.get('as_of')}); "
                                 f"a new cutoff is a new file")
            done.add(doc["key"])
    return done


def live_as_of(moros_env_collection: Moros) -> list[dict]:
    """The distinct as_of values the live JournalTotals collection holds, read-only."""
    return list(moros_env_collection.collection.aggregate(
        [{"$group": {"_id": "$as_of", "n": {"$sum": 1}}}], maxTimeMS=LONG_MAX_TIME_MS))


def check(as_of: dict[str, str]) -> int:
    with Moros.from_env(collection=JOURNAL_TOTALS_COLLECTION) as totals:
        live = live_as_of(totals)
    print(f"ledger cutoff : {as_of}")
    print(f"JournalTotals : {[(d['_id'], d['n']) for d in live] or 'empty'}")
    if len(live) == 1 and live[0]["_id"] == as_of:
        print("current -- the totals match the ledger's cutoff.")
        return 0
    print("STALE -- refresh the totals (the journal-totals skill).")
    return 1


def run(args: argparse.Namespace) -> None:
    space = SearchSpace.load()
    cutoff = ledger_cutoff(space, CoverageLedger())
    as_of = public_as_of(cutoff)
    if args.check:
        raise SystemExit(check(as_of))
    print(f"cutoff (coverage ledger, query {as_of['ledger_query_sha256'][:12]}): "
          f"FIRST_PDATE <= {as_of['pdate_through']}, FIRST_IDATE <= {as_of['idate_through']}")

    with Moros.from_env() as moros:
        loaded = check_loaded(moros, cutoff)
        print("exporting journal keys (read-only aggregation) ...")
        keys = export_keys(moros, args.all_screened)
    no_issn = sum(1 for k in keys if not k["issns"])
    print(f"{len(keys):,} journal keys ({'all screened' if args.all_screened else 'with a positive'}),"
          f" {no_issn:,} without an ISSN")

    output = args.output or default_output(as_of)
    output.parent.mkdir(parents=True, exist_ok=True)
    keys_csv = output.with_suffix(".keys.csv")
    with keys_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["key", "nlmid", "issns", "title", "screened", "positives"])
        writer.writeheader()
        for k in keys:
            writer.writerow({**k, "issns": " ".join(k["issns"])})

    done = already_done(output, as_of)
    todo = [k for k in keys if k["key"] not in done]
    if args.limit is not None:
        todo = sorted(random.Random(42).sample(todo, min(args.limit, len(todo))), key=lambda k: k["key"])
    print(f"{len(done):,} already in {output.name} | {len(todo):,} to count this run")
    if not todo:
        print("nothing to do.")
        return

    session = _session(args.max_workers)
    fetched_at = datetime.now(timezone.utc).isoformat()
    stats = Counter()
    failures: list[str] = []
    started = time.time()
    with output.open("a", encoding="utf-8") as sink, \
            ThreadPoolExecutor(max_workers=args.max_workers) as pool:
        futures = {pool.submit(count_journal, lambda q: epmc_count(session, q), k, as_of,
                               fetched_at, lambda q, m: epmc_pub_years(session, q, m)): k
                   for k in todo}
        for future in tqdm(as_completed(futures), total=len(futures), desc="journals", unit="journal"):
            key = futures[future]["key"]
            try:
                doc, calls = future.result()
            except Exception as exc:  # noqa: BLE001 -- network or a sum mismatch; retried next run
                stats["failed"] += 1
                failures.append(f"{key}: {exc!r}"[:240])
                continue
            stats["calls"] += calls
            stats[doc["status"]] += 1
            sink.write(json.dumps(doc) + "\n")
            sink.flush()
    session.close()
    elapsed = time.time() - started
    print(f"\n{stats[STATUS_OK]:,} counted, {stats[STATUS_NO_ISSN]:,} without an ISSN, "
          f"{stats['failed']:,} failed; {stats['calls']:,} calls in {elapsed:.0f}s "
          f"({stats['calls'] / elapsed if elapsed else 0:.1f} calls/s) -> {output}")
    for line in failures[:10]:
        print(f"  FAILED {line}")
    report = output.with_suffix(".report.json")
    report.write_text(json.dumps({
        "as_of": as_of, "loaded_check": loaded, "keys": len(keys), "already_done": len(done),
        "this_run": len(todo), "stats": dict(stats), "failures": failures,
        "elapsed_s": round(elapsed, 1), "max_workers": args.max_workers,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }, indent=2) + "\n", encoding="utf-8")
    print(f"report -> {report}")
    if failures:
        raise SystemExit(f"{len(failures)} journal(s) failed -- re-run the same command; "
                         f"counted journals are skipped")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true",
                        help="Print the ledger cutoff and whether moros's JournalTotals match it "
                             "(exit 1 when stale). Read-only, no Europe PMC calls.")
    parser.add_argument("--output", type=Path, default=None,
                        help="Default output/journal_totals_<pdate>_<idate>.jsonl")
    parser.add_argument("--max-workers", type=int, default=DEFAULT_MAX_WORKERS)
    parser.add_argument("--limit", type=int, default=None,
                        help="Count only N journals, a seeded random sample (smoke run).")
    parser.add_argument("--all-screened", action="store_true",
                        help="Every journal key in the corpus, not only those with a positive.")
    run(parser.parse_args())


if __name__ == "__main__":
    main()
