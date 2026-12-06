"""Deterministic vocabulary cleaning of enrichment values at ingestion (rule sets `c1` and `c2`).

The enrichment parsers (e1, e2, e3) **flag** a value outside the controlled vocabulary but never drop
it ("nothing is ever silently dropped"), so a flagged value would otherwise land in moros and surface
as a facet value no published vocabulary defines. This module is the one place those values are
resolved, on the ingestion side, whichever laptop or provider produced the events:

    events (raw, never edited) -> load_enrichment.py -> clean_fields() -> moros

It is pure and idempotent: cleaning a cleaned record changes nothing. Its only inputs are the
vocabularies of the **current published release** -- `curation_criteria/domain_vocab.json` and
`curation_criteria/e3/modelling_branch_vocab.json`, the files `schema/check_alignment.py` ties to
`schema/releases/<CURRENT>/vocab/` in dome-ml-observatory. e3's modelling vocabularies are a strict
superset of e2's and e1's, so every value valid under an older prompt stays valid here.

Rules, applied per closed field, in this order:

1. **case**    -- a value matching a label case-insensitively (after trimming) takes the label.
2. **dedup**   -- a repeated value is kept once.
3. **trimmed** -- a field over its `max_tags` keeps its first N values, in the model's order.
4. **moved**   -- a value that is not a term of its field but is a term of a sibling field of the same
   vocabulary (domain tiers 1-3; learning_paradigm / model_family / model_use) moves there, if that
   field has room under its cap and does not already hold it. Otherwise it is dropped
   (`dropped_full` / `dropped_duplicate`).
5. **dropped_unknown** -- a value that is a term of no field is dropped.

Rule set **c2** (2026-12-06, the default) is c1 plus one rule, applied to a value that is a label of no
field of its vocabulary, before it would be dropped:

4b. **alias** -- a value listed in the reviewed map `curation_criteria/cleaning/c2_aliases.json` (an EDAM
   exact synonym, a spelling variant, or a narrow synonym named in the label) becomes that label. It is
   kept if the label belongs to the value's own field; if it belongs to a sibling field, rule 4 moves it.

c1 stays reproducible (`--ruleset c1`). A further rule, or any change to the alias map, is a new rule
set (c3), never an edit of c1 or c2.

`model_type` is an open vocabulary (seed list + verbatim names, aliases already normalised by the
parser) and is never touched; nor are the parser's heuristic `model_type:excluded_kind:*` flags.

Every change is appended to `llm_enrichment.vocab_violations` as
`cleaned:<ruleset>:<field>:<action>:<value>` (moves as `...:<field>:moved_to_<target>:<value>`, aliases
as `...:<field>:alias:<value>-><label>`), so
the stored document says exactly what ingestion did and the raw event log still says what the model
returned.

Read-only audit over events files (no database), also writing the vocabulary-gap list:

    python3 enrichment_clean.py --events ../../../dome-ml-observatory-enrichment-runs/events/*/*.csv \\
        --gaps-md ../../docs/enrichment_vocab_gaps.md [--ruleset c1]
"""

from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import json
import sys
from dataclasses import dataclass, field as dc_field
from pathlib import Path
from typing import Any, Iterable

csv.field_size_limit(sys.maxsize)

RULESETS = ("c1", "c2")
RULESET = "c2"   # the default, what load_enrichment.py applies
REPO = Path(__file__).resolve().parents[2]
DOMAIN_VOCAB = REPO / "curation_criteria" / "domain_vocab.json"
MODELLING_VOCAB = REPO / "curation_criteria" / "e3" / "modelling_branch_vocab.json"
ALIASES = {"c2": REPO / "curation_criteria" / "cleaning" / "c2_aliases.json"}
ALIAS_GROUPS = {"domain": 0, "modelling": 1}   # index into GROUPS

DOMAIN_FIELDS = ("domain_tier1", "domain_tier2", "domain_tier3")
MODELLING_FIELDS = ("learning_paradigm", "model_family", "model_use")
GROUPS = (DOMAIN_FIELDS, MODELLING_FIELDS)
CLOSED_FIELDS = DOMAIN_FIELDS + MODELLING_FIELDS
# domain_tier1 is a scalar on the document (max_tags 1); every other closed field is a list.
SCALAR_FIELDS = ("domain_tier1",)
VIOLATIONS_PATH = "llm_enrichment.vocab_violations"


@dataclass(frozen=True)
class Vocab:
    labels: dict[str, dict[str, str]]   # field -> {lowercased label: label}
    caps: dict[str, int]
    sha256: str                         # of the two vocabulary files, then the ruleset's alias map
    ruleset: str = "c1"
    aliases: dict[int, dict[str, str]] = dc_field(default_factory=dict)   # group index -> {lowercased value: label}

    @property
    def prefix(self) -> str:
        return f"cleaned:{self.ruleset}:"

    def canonical(self, field: str, value: str) -> str | None:
        return self.labels[field].get(value.strip().lower())

    def alias(self, field: str, value: str) -> tuple[str, str] | None:
        """`(target field, label)` when the ruleset's alias map names a term for `value`, else None."""
        index = next(i for i, g in enumerate(GROUPS) if field in g)
        label = self.aliases.get(index, {}).get(value.strip().lower())
        if label is None:
            return None
        return next((f, label) for f in GROUPS[index] if self.canonical(f, label) == label)


def load_vocab(domain_path: Path = DOMAIN_VOCAB, modelling_path: Path = MODELLING_VOCAB,
               ruleset: str = RULESET) -> Vocab:
    if ruleset not in RULESETS:
        raise SystemExit(f"unknown cleaning ruleset {ruleset!r}; known: {RULESETS}")
    labels: dict[str, dict[str, str]] = {}
    caps: dict[str, int] = {}
    digest = hashlib.sha256()
    for path in (domain_path, modelling_path):
        raw = path.read_bytes()
        digest.update(raw)
        fields = json.loads(raw)["fields"]
        for name, spec in fields.items():
            if name not in CLOSED_FIELDS:
                continue
            labels[name] = {t["label"].strip().lower(): t["label"] for t in spec["terms"]}
            caps[name] = int(spec["max_tags"])
    missing = [f for f in CLOSED_FIELDS if f not in labels]
    if missing:
        raise SystemExit(f"vocabulary files lack closed fields {missing}: {domain_path}, {modelling_path}")
    aliases: dict[int, dict[str, str]] = {}
    if ruleset in ALIASES:
        raw = ALIASES[ruleset].read_bytes()
        digest.update(raw)
        aliases = _load_aliases(json.loads(raw), labels, ALIASES[ruleset])
    return Vocab(labels=labels, caps=caps, sha256=digest.hexdigest(), ruleset=ruleset, aliases=aliases)


def _load_aliases(doc: dict, labels: dict[str, dict[str, str]], path: Path) -> dict[int, dict[str, str]]:
    """Refuses a map whose target is not a label of its group, whose value already is one, or that
    lists a value twice: any of those would make cleaning depend on the order of the file."""
    out: dict[int, dict[str, str]] = {}
    problems = []
    for entry in doc["aliases"]:
        index = ALIAS_GROUPS.get(entry.get("group"))
        if index is None:
            problems.append(f"unknown group in {entry}")
            continue
        fields = GROUPS[index]
        value, label = entry["value"].strip().lower(), entry["label"]
        if not any(labels[f].get(label.lower()) == label for f in fields):
            problems.append(f"{entry['value']!r}: target {label!r} is not a label of the {entry['group']} vocabulary")
        if any(value in labels[f] for f in fields):
            problems.append(f"{entry['value']!r} is already a label of the {entry['group']} vocabulary")
        if value in out.setdefault(index, {}):
            problems.append(f"{entry['value']!r} is listed twice")
        out[index][value] = label
    if problems:
        raise SystemExit(f"{path}: " + "; ".join(problems))
    return out


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [v for v in value if isinstance(v, str) and v.strip()]


def clean_values(values: dict[str, Any], vocab: Vocab) -> tuple[dict[str, Any], list[str]]:
    """`values` maps closed field names (bare, e.g. `domain_tier2`) to their stored values; fields
    absent from `values` are neither read nor written. Returns `(cleaned, changes)`; `cleaned` has
    the same keys and shapes as `values`."""
    present = [f for f in CLOSED_FIELDS if f in values]
    prefix = vocab.prefix
    kept: dict[str, list[str]] = {}
    misplaced: list[tuple[str, str, str]] = []   # (from field, value, to field)
    changes: list[str] = []

    for field in present:
        out: list[str] = []
        for raw in _as_list(values[field]):
            label = vocab.canonical(field, raw)
            if label is None:
                group = next(g for g in GROUPS if field in g)
                target = next((g for g in group if g != field and vocab.canonical(g, raw) is not None), None)
                if target is not None:
                    misplaced.append((field, vocab.canonical(target, raw), target))
                    continue
                hit = vocab.alias(field, raw)
                if hit is None:
                    changes.append(f"{prefix}{field}:dropped_unknown:{raw}")
                    continue
                target, label = hit
                changes.append(f"{prefix}{field}:alias:{raw}->{label}")
                if target != field:
                    misplaced.append((field, label, target))
                    continue
            elif label != raw:
                changes.append(f"{prefix}{field}:case:{raw}->{label}")
            if label in out:
                changes.append(f"{prefix}{field}:dedup:{label}")
                continue
            out.append(label)
        cap = vocab.caps[field]
        for extra in out[cap:]:
            changes.append(f"{prefix}{field}:trimmed:{extra}")
        kept[field] = out[:cap]

    for source, label, target in misplaced:
        if target not in values:
            # The record does not carry the target field at all (e.g. an e1 event and model_use):
            # writing it would invent a value the prompt never produced for that field's question.
            changes.append(f"{prefix}{source}:dropped_unknown:{label}")
            continue
        bucket = kept.setdefault(target, [])
        if label in bucket:
            changes.append(f"{prefix}{source}:dropped_duplicate:{label}")
        elif len(bucket) >= vocab.caps[target]:
            changes.append(f"{prefix}{source}:dropped_full:{label}")
        else:
            bucket.append(label)
            changes.append(f"{prefix}{source}:moved_to_{target}:{label}")

    cleaned: dict[str, Any] = {}
    for field in present:
        out = kept.get(field, [])
        cleaned[field] = (out[0] if out else None) if field in SCALAR_FIELDS else out
    return cleaned, changes


def clean_fields(fields: dict[str, Any], vocab: Vocab) -> tuple[dict[str, Any], list[str]]:
    """The loader's form: `fields` is a `{leaf_path: value}` update (as `load_enrichment.event_to_update`
    builds it). Returns a new dict with the closed `content_filters.*` values cleaned and every change
    appended to `llm_enrichment.vocab_violations` (if that path is in the update)."""
    bare = {path.split(".", 1)[1]: value for path, value in fields.items()
            if path.startswith("content_filters.") and path.split(".", 1)[1] in CLOSED_FIELDS}
    if not bare:
        return dict(fields), []
    cleaned, changes = clean_values(bare, vocab)
    if not changes:
        return dict(fields), []
    out = dict(fields)
    for field, value in cleaned.items():
        out[f"content_filters.{field}"] = value
    if VIOLATIONS_PATH in out:
        out[VIOLATIONS_PATH] = list(out[VIOLATIONS_PATH] or []) + changes
    return out, changes


# --- read-only audit over events files ---------------------------------------------------------------

def _event_values(row: dict[str, str]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for field in CLOSED_FIELDS:
        if field not in row:
            continue
        try:
            parsed = json.loads(row[field] or "[]")
        except json.JSONDecodeError:
            parsed = []
        values[field] = parsed if isinstance(parsed, list) else []
    return values


def audit(paths: Iterable[Path], vocab: Vocab) -> dict:
    """Counts what ingestion will do to these events files, plus the parser's own flags. Only the last
    ok event per record counts, as in load_enrichment.iter_updates."""
    latest: dict[str, dict[str, str]] = {}
    files = []
    for path in paths:
        files.append(str(path))
        with path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if (row.get("parse_status") or "").strip() == "parse_error":
                    continue
                if (row.get("record_id") or "").strip():
                    latest[row["record_id"].strip()] = row
    actions: collections.Counter = collections.Counter()
    flags: collections.Counter = collections.Counter()
    records_cleaned = 0
    for row in latest.values():
        _, changes = clean_values(_event_values(row), vocab)
        records_cleaned += bool(changes)
        for change in changes:
            actions[change[len(vocab.prefix):]] += 1
        try:
            for flag in json.loads(row.get("vocab_violations") or "[]"):
                if isinstance(flag, str) and flag.startswith("model_type:"):
                    flags[flag] += 1
        except json.JSONDecodeError:
            pass
    return {"files": files, "records": len(latest), "records_cleaned": records_cleaned,
            "actions": actions, "model_type_flags": flags, "vocab_sha256": vocab.sha256,
            "ruleset": vocab.ruleset}


def gaps_markdown(result: dict) -> str:
    lines = [
        "# Enrichment vocabulary gaps",
        "",
        "Generated by `moros_pipeline/scripts/enrichment_clean.py --gaps-md` (read-only, deterministic) "
        "from the events files listed at the end. Do not edit by hand; re-run it.",
        "",
        f"- Records (last ok event per record): {result['records']:,}",
        f"- Records changed by ingestion cleaning `{result['ruleset']}`: {result['records_cleaned']:,}",
        f"- Vocabularies (domain + e3 modelling{' + alias map' if result['ruleset'] in ALIASES else ''}) "
        f"sha256: `{result['vocab_sha256'][:16]}…`",
        "",
        "## What ingestion cleaning does",
        "",
        "`dropped_unknown` values are candidates for a later vocabulary version; `moved_to_*` values were "
        "real terms the model put in the wrong field; `alias` values were mapped to a label by the reviewed "
        "map in `curation_criteria/cleaning/` (c2 onwards).",
        "",
        "| Count | Field | Action | Value |",
        "|---:|---|---|---|",
    ]
    for key, n in sorted(result["actions"].items(), key=lambda kv: (-kv[1], kv[0])):
        field, action, value = key.split(":", 2)
        lines.append(f"| {n:,} | {field} | {action} | {value.replace('|', '/')} |")
    lines += [
        "",
        "## model_type flags (kept, not cleaned)",
        "",
        "`model_type` is an open vocabulary. These are the parser's heuristic flags for items the prompt's "
        "rules exclude (optimisers that only tune another model, simulations, tasks, components). They stay "
        "in the record; the counts are here for the next prompt version. Top 60:",
        "",
        "| Count | Flag |",
        "|---:|---|",
    ]
    for flag, n in result["model_type_flags"].most_common(60):
        lines.append(f"| {n:,} | {flag.replace('|', '/')} |")
    lines += ["", "## Events files", ""] + [f"- `{Path(p).as_posix().split('/events/')[-1]}`" for p in result["files"]]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--events", type=Path, nargs="+", required=True)
    parser.add_argument("--gaps-md", type=Path, default=None, help="Write the vocabulary-gap list here.")
    parser.add_argument("--ruleset", choices=RULESETS, default=RULESET)
    args = parser.parse_args()
    vocab = load_vocab(ruleset=args.ruleset)
    result = audit(sorted(args.events), vocab)
    print(f"{len(result['files'])} file(s), {result['records']:,} records, "
          f"{result['records_cleaned']:,} changed by cleaning {vocab.ruleset}")
    by_action = collections.Counter()
    for key, n in result["actions"].items():
        field, action, _ = key.split(":", 2)
        by_action[(field, action)] += n
    for (field, action), n in sorted(by_action.items()):
        print(f"  {n:6,}  {field}:{action}")
    if args.gaps_md:
        args.gaps_md.write_text(gaps_markdown(result), encoding="utf-8")
        print(f"wrote {args.gaps_md}")


if __name__ == "__main__":
    main()
