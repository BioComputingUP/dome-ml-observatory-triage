"""Migrates every existing document from schema v1.9.2 to v1.10.0, in place.

v1.10.0 adds one group, `publication_metadata.journal_ids` {key, nlmid, issn, essn,
iso_abbreviation}: the journal's identifiers as Europe PMC gives them, and the key the Observatory
groups journals by and joins each journal's total output (the JournalTotals collection) on.

**Every existing document gets the same constant: every leaf null**, "never looked up". The values
arrive afterwards per document, through `load_fields.py --mode journal_ids` (off the
`fetch_epmc_metadata.py` pass and `join_journal_ids.py`). Not a `record_modified` stamp: an empty
new group changes nothing the observatory's metadata exposes.

**Rollback is a constant**: `--reverse` sets the version back to 1.9.2 and removes the group. It
refuses once a journal key has landed, because that would discard real values; roll the
`journal_ids` load back first (`moros_write.py --rollback`).

Order (schema/README.md): publish v1.10.0 in dome-ml-observatory and run check_alignment.py first;
then this migration; then `load_fields.py --mode journal_ids`.

    python3 migrate_v1_10_0.py                     # dry run: pre-flight checks, writes nothing
    python3 migrate_v1_10_0.py --confirm           # migrate
    python3 migrate_v1_10_0.py --reverse --confirm # undo (refused once journal keys have landed)
"""

from __future__ import annotations

import argparse
import json

from moros_client import Moros
from moros_write import JOURNAL_IDS_FIELDS, REPORT_DIR, ROLLBACK_DIR, SafeWriter, new_run_id, utc_now_iso

MODE = "migrate_v1_10_0"
FROM_VERSIONS = ("1.9.2",)
TO_VERSION = "1.10.0"
REVERSE_VERSION = "1.9.2"

# The constant applied to every document; SafeWriter.validate checks it against WRITE_MODES[MODE].
JOURNAL_IDS_GROUP = "publication_metadata.journal_ids"
FORWARD_SET = {"schema_version": TO_VERSION, **{path: None for path in JOURNAL_IDS_FIELDS}}
REVERSE_SET = {"schema_version": REVERSE_VERSION}
REVERSE_UNSET = (JOURNAL_IDS_GROUP,)

# A journal key (or "" -- looked up, none) on any document means the backfill has landed and
# --reverse would destroy it.
POPULATED_MARKERS: tuple[dict, ...] = (
    {"publication_metadata.journal_ids.key": {"$type": "string"}},
)


def reverse_update() -> dict:
    return {"$set": REVERSE_SET, "$unset": {path: "" for path in REVERSE_UNSET}}


def preflight(moros: Moros) -> dict:
    """Refuses to guess about a collection that is not in the state this migration expects."""
    versions = moros.histogram("schema_version")
    total = sum(versions.values())

    print(f"target: {moros.describe()}")
    print(f"schema_version histogram : {versions}")

    unexpected = {v: n for v, n in versions.items() if v not in (*FROM_VERSIONS, TO_VERSION)}
    if unexpected:
        raise SystemExit(
            f"refusing to migrate: {unexpected} documents are at a schema version this migration "
            f"does not know how to reason about. Investigate before writing."
        )

    at_from = sum(versions.get(v, 0) for v in FROM_VERSIONS)
    at_to = versions.get(TO_VERSION, 0)
    if at_to and at_from:
        print(f"NOTE: mixed state -- {at_to:,} already at {TO_VERSION}, {at_from:,} still at "
              f"{FROM_VERSIONS}. This migration is idempotent; it will finish the remainder.")
    return {"total": total, "at_from": at_from, "at_to": at_to, "versions": versions}


def reverse_preflight(moros: Moros) -> None:
    """`--reverse` stamps 1.9.2 back. Once journal keys have landed that would discard them."""
    landed = {json.dumps(marker): moros.count(marker) for marker in POPULATED_MARKERS}
    if any(landed.values()):
        raise SystemExit(
            f"refusing to reverse: journal_ids values have landed since the migration -- {landed}. "
            f"Roll the journal_ids load back first (moros_write.py --rollback)."
        )


def run(confirm: bool, reverse: bool) -> None:
    run_id = new_run_id(f"{MODE}_reverse" if reverse else MODE)
    with Moros.from_env() as moros:
        # Reuse the mode allowlist rather than trusting the constants above -- one source of truth.
        writer = SafeWriter(moros, mode=MODE, run_id=run_id, dry_run=not confirm)
        writer.validate(FORWARD_SET)
        writer.validate(REVERSE_SET)

        if reverse:
            reverse_preflight(moros)
            query = {"schema_version": TO_VERSION}
            update = reverse_update()
            n_target = moros.count(query)
            print(f"reverse: {n_target:,} documents at {TO_VERSION} -> {REVERSE_VERSION}")
        else:
            stats = preflight(moros)
            query = {"schema_version": {"$in": list(FROM_VERSIONS)}}
            update = {"$set": FORWARD_SET}
            n_target = stats["at_from"]
            print(f"forward: {n_target:,} documents at {'/'.join(FROM_VERSIONS)} -> {TO_VERSION}")

        if n_target == 0:
            print("nothing to do -- already in the target state.")
            return

        if not confirm:
            sample = moros.find_one(query, {"schema_version": 1})
            print("\nDRY RUN -- nothing written. One document as it stands now:")
            print(f"  {json.dumps(sample, indent=2, default=str)}")
            print(f"\nre-run with --confirm to write. Inverse afterwards: "
                  f"python3 {MODE}.py --reverse --confirm")
            return

        ROLLBACK_DIR.mkdir(parents=True, exist_ok=True)
        rollback_path = ROLLBACK_DIR / f"{run_id}.rollback.json"
        rollback_path.write_text(json.dumps({
            "run_id": run_id,
            "kind": "constant-inverse",
            "why": "this migration sets one identical constant on every document, so the inverse is "
                   "a single updateMany rather than a per-document snapshot",
            "target": moros.describe(),
            "taken_at": utc_now_iso(),
            "documents": n_target,
            "reverse_command": f"python3 {MODE}.py --reverse --confirm",
            "reverse_filter": {"schema_version": TO_VERSION},
            "reverse_update": reverse_update(),
        }, indent=2) + "\n", encoding="utf-8")
        print(f"rollback spec -> {rollback_path}")

        result = moros.collection.update_many(query, update)
        print(f"matched {result.matched_count:,}, modified {result.modified_count:,}")

        after = moros.histogram("schema_version")
        print(f"\nschema_version now : {after}")

        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        report = REPORT_DIR / f"{run_id}.report.json"
        report.write_text(json.dumps({
            "run_id": run_id,
            "direction": "reverse" if reverse else "forward",
            "target": moros.describe(),
            "finished_at": utc_now_iso(),
            "matched": result.matched_count,
            "modified": result.modified_count,
            "schema_version_after": {str(k): v for k, v in after.items()},
            "rollback": str(rollback_path),
        }, indent=2) + "\n", encoding="utf-8")
        print(f"report -> {report}")

        expected = TO_VERSION if not reverse else REVERSE_VERSION
        if list(after) != [expected]:
            raise SystemExit(
                f"POST-FLIGHT FAILED: expected every document at {expected}, got {after}"
            )
        print("\npost-flight checks passed.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm", action="store_true", help="Actually write. Off by default.")
    parser.add_argument("--reverse", action="store_true", help="Apply the documented inverse.")
    args = parser.parse_args()
    run(args.confirm, args.reverse)


if __name__ == "__main__":
    main()
