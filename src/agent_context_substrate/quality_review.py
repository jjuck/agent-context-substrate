"""Private, reproducible review sheets. Never infer human scores from artifact fields."""

from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import defaultdict, deque
from itertools import cycle
from pathlib import Path
from typing import Any

from .artifact_archive import archive_path_for, open_artifact
from .safe_paths import is_safe_project_artifact_path, safe_child_path
from .wiki_pages import collect_durable_wiki_pages

SUMMARY_FIELDS = (
    "actual_state",
    "expected_decisions",
    "recovered_decisions",
    "expected_next",
    "missing_next",
    "invented_next",
    "unsupported_completion",
)
WIKI_FIELDS = (
    "claims",
    "supported",
    "faithfulness",
    "coverage",
    "currency",
    "readability",
    "nonduplication",
    "critical_errors",
    "lost_edits",
)
STATES = {"completed", "active", "blocked", "unknown"}


def _digest(path: Path) -> str:
    with open_artifact(path) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sample(pool: dict[str, list[dict]], count: int, seed: str) -> list[dict]:
    # Round-robin across observable strata. The actual state is filled by a reviewer.
    def key(item: dict) -> bytes:
        return hashlib.sha256(f"{seed}/{item['artifact']}".encode()).digest()

    buckets = [deque(sorted(pool[name], key=key)) for name in sorted(pool) if pool[name]]
    if count < 1 or sum(map(len, buckets)) < count:
        raise ValueError(f"need {count} eligible samples, found {sum(map(len, buckets))}")
    selected = []
    for bucket in cycle(buckets):
        if bucket:
            selected.append(bucket.popleft())
        if len(selected) == count:
            return selected
    raise ValueError("empty sample pool")


def _sessions(root: Path) -> dict[str, list[dict]]:
    exports = root / "data" / "exports"
    ledger = json.loads((root / "data/index/session_ledger.json").read_text(encoding="utf-8"))
    pool = defaultdict(list)
    seen = set()
    for record in ledger["session_finalize"].values():
        if record.get("status") != "completed":
            continue
        session = record.get("session_id")
        if not session or session in seen:
            continue
        raw = Path(record["artifact_paths"].get("raw_export_path", ""))
        if not raw.is_file():
            raw = archive_path_for(raw)
        if not raw.is_file() or not is_safe_project_artifact_path(raw, root, "data", "exports"):
            continue
        path = safe_child_path(exports / "summaries", session, "-unit-v2.json")
        if not path.is_file() or not is_safe_project_artifact_path(path, root, "data", "exports", "summaries"):
            continue
        unit = json.loads(path.read_text(encoding="utf-8"))
        if unit.get("session_id") != session:
            continue
        metadata = unit.get("metadata") or {}
        state = str(unit.get("state", "")).lower()
        if state not in STATES:
            state = "next" if unit.get("next_actions") else "open" if unit.get("open_questions") else "unknown"
        pool[state].append(
            {
                "artifact": path.relative_to(root).as_posix(),
                "raw": raw.relative_to(root).as_posix(),
                "stratum": state,
                "model": metadata.get("model"),
                "mode": metadata.get("mode"),
                "prompt_version": metadata.get("prompt_version"),
            }
        )
        seen.add(session)
    return pool


def prepare_review(
    root: Path,
    wiki: Path,
    output: Path,
    *,
    seed: str,
    sessions: int = 30,
    topics: int = 10,
    retrieval_report: Path | None = None,
) -> dict:
    root, wiki, output = root.resolve(), wiki.resolve(), output.resolve()
    if output.is_relative_to(root) or output.is_relative_to(wiki):
        raise ValueError("choose a private directory outside the project and wiki")
    summaries = _sample(_sessions(root), sessions, seed)
    pages = [{"artifact": p.relative_to(wiki).as_posix()} for p in collect_durable_wiki_pages(wiki) if p.is_file()]
    selected = {"summary": summaries, "wiki": _sample({"wiki": pages}, topics, seed)}
    for kind, items in selected.items():
        for number, item in enumerate(items, 1):
            item["id"] = f"{kind}-{number:03}"
            item["sha256"] = _digest((root if kind == "summary" else wiki) / item["artifact"])
            if kind == "summary":
                item["raw_sha256"] = _digest(root / item["raw"])
    manifest = {"schema_version": 1, "seed": seed, "samples": selected}
    sheets = {"summary": SUMMARY_FIELDS, "wiki": WIKI_FIELDS}
    if retrieval_report:
        evaluation = json.loads(retrieval_report.read_text(encoding="utf-8-sig"))
        manifest["retrieval_sha256"] = _digest(retrieval_report)
        selected["answers"] = [
            {"id": f"answer-{number:03}", "query_id": row["id"], "category": row["category"]}
            for number, row in enumerate(evaluation["per_query"], 1)
        ]
        sheets["answers"] = ("wrong_confirmation",)
    output.mkdir(parents=True, exist_ok=False)
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    for kind, fields in sheets.items():
        with (output / f"{kind}.csv").open("x", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            writer.writerow(["id", *fields, "notes"])
            for item in selected[kind]:
                writer.writerow([item["id"], *([""] * (len(fields) + 1))])
    return {"samples": {k: len(v) for k, v in selected.items()}, "seed": seed}


def _scores(directory: Path, kind: str, fields: tuple, samples: list[dict]) -> list[dict]:
    remaining = {item["id"] for item in samples}
    scores = []
    with (directory / f"{kind}.csv").open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            label = row["id"]
            if label not in remaining:
                raise ValueError(f"unknown or duplicate review ID: {label}")
            remaining.remove(label)
            if not any(row[f] for f in fields):
                continue
            if not all(row[f] for f in fields):
                raise ValueError(f"incomplete review: {label}")
            data = {f: int(row[f]) for f in fields if f != "actual_state"}
            if min(data.values()) < 0:
                raise ValueError(f"negative score: {label}")
            if kind == "summary":
                if row["actual_state"] not in STATES:
                    raise ValueError(f"invalid state: {label}")
                data["actual_state"] = row["actual_state"]
                if (
                    data["recovered_decisions"] > data["expected_decisions"]
                    or data["missing_next"] > data["expected_next"]
                ):
                    raise ValueError(f"invalid numerator: {label}")
            elif kind == "answers":
                if data["wrong_confirmation"] not in (0, 1):
                    raise ValueError(f"invalid answer rating: {label}")
                data["id"] = label
            elif data["supported"] > data["claims"] or any(not 1 <= data[f] <= 5 for f in WIKI_FIELDS[2:7]):
                raise ValueError(f"invalid wiki rating: {label}")
            scores.append(data)
    if remaining:
        raise ValueError("review rows missing")
    return scores


def _ratio(numerator: int, denominator: int) -> dict:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": numerator / denominator if denominator else None,
    }


def score_review(directory: Path) -> dict[str, Any]:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    samples = manifest["samples"]
    sessions = _scores(directory, "summary", SUMMARY_FIELDS, samples["summary"])
    pages = _scores(directory, "wiki", WIKI_FIELDS, samples["wiki"])
    unfinished = [s for s in sessions if s["actual_state"] in {"active", "blocked"} and s["expected_next"]]
    result = {
        "seed": manifest["seed"],
        "manifest_sha256": _digest(directory / "manifest.json"),
        "summary": {
            "reviewed": _ratio(len(sessions), len(samples["summary"])),
            "decision_recall": _ratio(
                sum(s["recovered_decisions"] for s in sessions), sum(s["expected_decisions"] for s in sessions)
            ),
            "next_step_miss": _ratio(sum(s["missing_next"] > 0 for s in unfinished), len(unfinished)),
            "invented_next_on_completed": _ratio(
                sum(s["invented_next"] > 0 for s in sessions if s["actual_state"] == "completed"),
                sum(s["actual_state"] == "completed" for s in sessions),
            ),
            "unsupported_completion": _ratio(sum(s["unsupported_completion"] > 0 for s in sessions), len(sessions)),
        },
        "wiki": {
            "reviewed": _ratio(len(pages), len(samples["wiki"])),
            "claim_support": _ratio(sum(w["supported"] for w in pages), sum(w["claims"] for w in pages)),
            **{f: _ratio(sum(w[f] for w in pages), len(pages)) for f in WIKI_FIELDS[2:7]},
            **{f: _ratio(sum(w[f] > 0 for w in pages), len(pages)) for f in WIKI_FIELDS[7:]},
        },
    }
    if "answers" in samples:
        answers = _scores(directory, "answers", ("wrong_confirmation",), samples["answers"])
        result["answers"] = {
            "retrieval_sha256": manifest["retrieval_sha256"],
            "reviewed": _ratio(len(answers), len(samples["answers"])),
            "wrong_confirmation": _ratio(sum(a["wrong_confirmation"] for a in answers), len(answers)),
        }
    return result


def prepare_wiki_comparison(
    before_wiki: Path, after_wiki: Path, output: Path, *, seed: str, topics: int = 10,
) -> dict:
    """Freeze matching pages for a paired human review; blank scores stay unknown."""
    before_wiki, after_wiki, output = before_wiki.resolve(), after_wiki.resolve(), output.resolve()
    if output.is_relative_to(before_wiki) or output.is_relative_to(after_wiki):
        raise ValueError("choose a private directory outside both wikis")
    before = {p.relative_to(before_wiki).as_posix(): p for p in collect_durable_wiki_pages(before_wiki)}
    after = {p.relative_to(after_wiki).as_posix(): p for p in collect_durable_wiki_pages(after_wiki)}
    selected = _sample({"wiki": [{"artifact": name} for name in before.keys() & after.keys()]}, topics, seed)
    manifest = {"schema_version": "wiki_comparison_v1", "seed": seed, "samples": [],
                "conditions": {"matching": "same relative durable page path", "topics": topics},
                "procedure": "Read both frozen pages, verify each evidence-dependent claim against the named sources, "
                "fill both rows with source references, then run wiki-review --score DIRECTORY.",
                "unverified": "Source truth and human ratings require a human reviewer; blank rows are unreviewed.",
                "instructions": "Human review required. Inspect source evidence for each claim; enter evidence references and notes. "
                "Scores: faithfulness/coverage/currency/readability/nonduplication 1-5. Other fields are counts."}
    output.mkdir(parents=True, exist_ok=False)
    for number, item in enumerate(selected, 1):
        entry = {"id": f"wiki-{number:03}", "topic": item["artifact"]}
        for stage, pages in (("before", before), ("after", after)):
            source = pages[item["artifact"]]
            snapshot = f"{entry['id']}-{stage}.md"
            text = source.read_text(encoding="utf-8")
            (output / snapshot).write_text(text, encoding="utf-8")
            entry[stage] = {"snapshot": snapshot, "sha256": _digest(output / snapshot),
                            "source_sha256": _digest(source),
                            "evidence_refs": sorted({a or b for a, b in
                                re.findall(r"\]\(([^)]+)\)|\[\[([^\]]+)\]\]", text)})}
        manifest["samples"].append(entry)
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    with (output / "wiki-paired.csv").open("x", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "stage", *WIKI_FIELDS, "evidence_refs", "notes"])
        for entry in manifest["samples"]:
            for stage in ("before", "after"):
                writer.writerow([entry["id"], stage, *([""] * (len(WIKI_FIELDS) + 2))])
    return {"topics": topics, "paired_rows": topics * 2, "seed": seed, "human_verified": False}


def score_wiki_comparison(directory: Path) -> dict:
    directory = directory.resolve()
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("schema_version") != "wiki_comparison_v1":
        raise ValueError("not a paired wiki comparison")
    expected = {(item["id"], stage) for item in manifest["samples"] for stage in ("before", "after")}
    for item in manifest["samples"]:
        for stage in ("before", "after"):
            snapshot = (directory / item[stage]["snapshot"]).resolve()
            if not snapshot.is_relative_to(directory) or _digest(snapshot) != item[stage]["sha256"]:
                raise ValueError("review snapshot changed")
    scores = {"before": {}, "after": {}}
    with (directory / "wiki-paired.csv").open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            key = row["id"], row["stage"]
            if key not in expected:
                raise ValueError("unknown or duplicate paired review row")
            expected.remove(key)
            if not any(row[f] for f in WIKI_FIELDS):
                continue
            if not all(row[f] for f in WIKI_FIELDS) or not row["evidence_refs"].strip():
                raise ValueError("complete scores and human evidence references required")
            values = {f: int(row[f]) for f in WIKI_FIELDS}
            if min(values.values()) < 0 or values["supported"] > values["claims"]:
                raise ValueError("invalid claim counts")
            if any(not 1 <= values[f] <= 5 for f in WIKI_FIELDS[2:7]):
                raise ValueError("wiki ratings must be 1-5")
            scores[key[1]][key[0]] = values
    if expected:
        raise ValueError("paired review rows missing")
    paired = scores["before"].keys() & scores["after"].keys()
    result = {"seed": manifest["seed"], "manifest_sha256": _digest(directory / "manifest.json"),
              "topics": len(manifest["samples"]), "paired_reviewed": len(paired), "stages": {}}
    for stage in ("before", "after"):
        rows = [scores[stage][label] for label in paired]
        result["stages"][stage] = {
            "claim_support": _ratio(sum(r["supported"] for r in rows), sum(r["claims"] for r in rows)),
            **{f: _ratio(sum(r[f] for r in rows), len(rows)) for f in WIKI_FIELDS[2:7]},
            **{f: sum(r[f] for r in rows) for f in WIKI_FIELDS[7:]},
        }
    result["delta"] = {
        f: (result["stages"]["after"][f]["value"] - result["stages"]["before"][f]["value"])
        if result["stages"]["after"][f]["value"] is not None and result["stages"]["before"][f]["value"] is not None else None
        for f in ("claim_support", *WIKI_FIELDS[2:7])
    }
    after = result["stages"]["after"]
    complete = len(paired) == len(manifest["samples"]) and len(paired) >= 10
    result["acceptance_passed"] = bool(complete and after["claim_support"]["value"] is not None
        and after["claim_support"]["value"] >= .95 and all(after[f]["value"] >= 4 for f in WIKI_FIELDS[2:7])
        and after["critical_errors"] == 0 and after["lost_edits"] == 0)
    return result
