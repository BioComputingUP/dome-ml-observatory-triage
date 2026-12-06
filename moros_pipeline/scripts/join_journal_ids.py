"""Joins the metadata pass's journal identifiers to document ids: `pid_journal_ids.csv` for
`load_fields.py --mode journal_ids` (schema v1.10.0).

The join key comes from OUR corpus row (`fetch_epmc_metadata.metadata_key`), never from Europe
PMC's echo -- the rule `build_data_links.py` uses, imported rather than restated. A later fetch of the
same key supersedes an earlier one.

Only keys Europe PMC answered (a non-blank `epmc_id`) produce a row, and every such row is written,
empty identifiers included: that is "looked up, Europe PMC named no journal" (a preprint), which the
schema stores as `key: ""` rather than null so the next backfill does not ask again. A key Europe PMC
never answered produces no row, and its document keeps null ("never looked up").

    python3 join_journal_ids.py --keys ../output/corpus_keys.csv \\
        --metadata ../output/epmc_metadata_v1_10_0.csv
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter
from pathlib import Path

from fetch_epmc_metadata import JOURNAL_COLUMNS, metadata_key

csv.field_size_limit(sys.maxsize)

THIS_DIR = Path(__file__).resolve().parent
FOLDER_DIR = THIS_DIR.parent
DEFAULT_KEYS = FOLDER_DIR / "output" / "corpus_keys.csv"
DEFAULT_METADATA = FOLDER_DIR / "output" / "epmc_metadata_v1_10_0.csv"
DEFAULT_OUTPUT = FOLDER_DIR / "output" / "pid_journal_ids.csv"
OUTPUT_COLUMNS = ["pid", *JOURNAL_COLUMNS]


def load_journal_metadata(path: Path) -> dict[tuple[str, str], dict[str, str]]:
    """(key_type, key) -> the four journal columns, for keys Europe PMC answered. Refuses a file
    that predates v1.10.0 rather than reading its missing columns as "no journal"."""
    index: dict[tuple[str, str], dict[str, str]] = {}
    with path.open(newline="", encoding="utf-8", errors="replace") as f:
        reader = csv.DictReader(f)
        missing = [c for c in JOURNAL_COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise SystemExit(f"{path} has no {missing} columns: it was written before v1.10.0. "
                             f"Run fetch_epmc_metadata.py with a new --output first.")
        for row in reader:
            key = (row.get("key_type") or "", row.get("key") or "")
            if not (row.get("epmc_id") or "").strip():
                # A miss does not supersede an earlier answer for the same key.
                continue
            index[key] = {c: (row.get(c) or "").strip() for c in JOURNAL_COLUMNS}
    return index


def join(keys_path: Path, metadata_path: Path, output_path: Path) -> Counter:
    metadata = load_journal_metadata(metadata_path)
    stats: Counter = Counter()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with keys_path.open(newline="", encoding="utf-8", errors="replace") as fin, \
            output_path.open("w", newline="", encoding="utf-8") as fout:
        writer = csv.DictWriter(fout, fieldnames=OUTPUT_COLUMNS)
        writer.writeheader()
        for row in csv.DictReader(fin):
            stats["documents"] += 1
            pid = (row.get("pid") or "").strip()
            key = metadata_key(row)
            if not pid or key is None:
                stats["no_key"] += 1
                continue
            found = metadata.get(key)
            if found is None:
                stats["not_answered"] += 1
                continue
            writer.writerow({"pid": pid, **found})
            stats["written"] += 1
            if found["journal_nlmid"]:
                stats["with_nlmid"] += 1
            elif found["journal_issn"] or found["journal_essn"]:
                stats["issn_only"] += 1
            else:
                stats["no_journal_id"] += 1
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keys", type=Path, default=DEFAULT_KEYS,
                        help="corpus_keys.csv (scripts/export_corpus_keys.py)")
    parser.add_argument("--metadata", type=Path, default=DEFAULT_METADATA,
                        help="fetch_epmc_metadata.py output written at v1.10.0 or later")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    stats = join(args.keys, args.metadata, args.output)
    print(f"join_journal_ids: {stats['documents']:,} documents -> {stats['written']:,} rows "
          f"({stats['with_nlmid']:,} with an NLM id, {stats['issn_only']:,} ISSN only, "
          f"{stats['no_journal_id']:,} answered with no journal id); "
          f"{stats['not_answered']:,} not answered, {stats['no_key']:,} with no key -> {args.output}")


if __name__ == "__main__":
    main()
