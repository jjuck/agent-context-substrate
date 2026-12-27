"""Private, reproducible review sheets. Never infer human scores from artifact fields."""

from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import defaultdict, deque
from collections.abc import Iterator
from itertools import cycle
from pathlib import Path, PureWindowsPath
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
SUMMARY_MINIMUM = 30
WIKI_MINIMUM = 10
HOLDOUT_MINIMUM = 30
NO_ANSWER_CATEGORIES = {"no_answer", "unanswerable"}
SAMPLE_IDENTITIES = {"summary": ("artifact", "raw"), "wiki": ("artifact",), "answers": ("query_id",)}
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")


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
        paths = record.get("artifact_paths")
        raw_path = paths.get("raw_export_path") if isinstance(paths, dict) else None
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        raw = root / raw_path
        if not is_safe_project_artifact_path(raw, root, "data", "exports"):
            continue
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
                "raw": raw.resolve().relative_to(root).as_posix(),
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
    wiki: Path | None,
    output: Path,
    *,
    seed: str,
    sessions: int = SUMMARY_MINIMUM,
    topics: int = WIKI_MINIMUM,
    retrieval_report: Path | None = None,
) -> dict:
    root, output = root.resolve(), output.resolve()
    wiki = wiki.resolve() if wiki is not None else None
    if output.is_relative_to(root) or (wiki is not None and output.is_relative_to(wiki)):
        raise ValueError("choose a private directory outside the project and wiki")
    if sessions < 0 or topics < 0:
        raise ValueError("sample counts must be nonnegative")
    if not (sessions or topics or retrieval_report):
        raise ValueError("select sessions, wiki topics, or a retrieval report")
    if topics and wiki is None:
        raise ValueError("specify --wiki-root when --topics is greater than zero")
    summaries = _sample(_sessions(root), sessions, seed) if sessions else []
    pages = []
    if topics and wiki is not None:
        candidates = [
            {"artifact": path.relative_to(wiki).as_posix()}
            for path in collect_durable_wiki_pages(wiki)
            if path.is_file()
        ]
        pages = _sample({"wiki": candidates}, topics, seed)
    selected = {"summary": summaries, "wiki": pages}
    for kind, items in selected.items():
        for number, item in enumerate(items, 1):
            item["id"] = f"{kind}-{number:03}"
            item["sha256"] = _digest((root if kind == "summary" else wiki) / item["artifact"])
            if kind == "summary":
                item["raw_sha256"] = _digest(root / item["raw"])
    manifest = {"schema_version": 1, "seed": seed, "samples": selected}
    sheets = {"summary": SUMMARY_FIELDS, "wiki": WIKI_FIELDS}
    if retrieval_report:
        report_bytes = retrieval_report.read_bytes()
        manifest["retrieval_sha256"] = hashlib.sha256(report_bytes).hexdigest()
        selected["answers"] = _answer_samples(report_bytes)
        sheets["answers"] = ("wrong_confirmation",)
    if not any(selected.values()):
        raise ValueError("retrieval report has no queries to review")
    for kind, items in selected.items():
        _validate_unique(kind, items, *SAMPLE_IDENTITIES[kind])
    output.mkdir(parents=True, exist_ok=False)
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    for kind, fields in sheets.items():
        with (output / f"{kind}.csv").open("x", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            writer.writerow(["id", *fields, "notes"])
            for item in selected[kind]:
                writer.writerow([item["id"], *([""] * (len(fields) + 1))])
    return {"samples": {k: len(v) for k, v in selected.items()}, "seed": seed}


def _validate_unique(kind: str, samples: list[dict], *identifiers: str) -> None:
    if not isinstance(samples, list) or any(not isinstance(item, dict) for item in samples):
        raise ValueError(f"invalid {kind} samples")
    for field in ("id", *identifiers):
        values = [item.get(field) for item in samples]
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError(f"invalid {kind} sample {field}")
        if len(values) != len(set(values)):
            raise ValueError(f"duplicate {kind} sample {field}")


def _validate_query_labels(queries: list[dict]) -> None:
    for query in queries:
        category = query.get("category")
        if not isinstance(category, str) or not category.strip():
            raise ValueError("invalid category in retrieval query")
        if query.get("split") not in (None, "development", "holdout"):
            raise ValueError("invalid split in retrieval query")


def _answer_samples(report_bytes: bytes) -> list[dict]:
    evaluation = json.loads(report_bytes)
    queries = evaluation.get("per_query") if isinstance(evaluation, dict) else None
    if not isinstance(queries, list) or any(not isinstance(row, dict) for row in queries):
        raise ValueError("invalid retrieval report query list")
    if "queries" in evaluation and (type(evaluation["queries"]) is not int or evaluation["queries"] != len(queries)):
        raise ValueError("retrieval report query count disagrees with its rows")
    samples = [
        {"id": f"answer-{number:03}", "query_id": row.get("id"), "category": row.get("category"),
         **({"split": row["split"]} if "split" in row else {})}
        for number, row in enumerate(queries, 1)
    ]
    _validate_query_labels(samples)
    return samples


def _review_rows(directory: Path, kind: str, fields: tuple[str, ...]) -> Iterator[dict[str, str]]:
    with (directory / f"{kind}.csv").open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        try:
            columns = reader.fieldnames or []
            if len(columns) != len(set(columns)) or not set(fields).issubset(columns):
                raise ValueError(f"invalid {kind} review header")
            for row in reader:
                if None in row or any(row[field] is None for field in fields):
                    raise ValueError(f"invalid {kind} review row at line {reader.line_num}")
                yield {field: row[field].strip() for field in fields}
        except csv.Error as exc:
            raise ValueError(f"invalid {kind} review CSV at line {reader.line_num}: {exc}") from exc


def _scores(directory: Path, kind: str, fields: tuple, samples: list[dict]) -> list[dict]:
    _validate_unique(kind, samples, *SAMPLE_IDENTITIES[kind])
    remaining = {item["id"] for item in samples}
    scores = []
    for row in _review_rows(directory, kind, ("id", *fields)):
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


def _threshold(metric: dict, *, at_least: float | None = None, at_most: float | None = None) -> bool | None:
    value = metric["value"]
    if value is None:
        return None
    return (at_least is None or value >= at_least) and (at_most is None or value <= at_most)


def _acceptance(coverage: dict[str, bool | None], checks: dict[str, bool | None]) -> dict:
    if not all(coverage.values()) or None in checks.values():
        status = "insufficient_evidence"
    else:
        status = "passed" if all(checks.values()) else "failed"
    return {"status": status, "checks": {**coverage, **checks}}


def _review_coverage(reviewed: dict, minimum: int) -> dict[str, bool]:
    return {
        "minimum_reviewed": reviewed["numerator"] >= minimum,
        "all_samples_reviewed": reviewed["value"] == 1,
    }


def _wiki_thresholds(wiki: dict, *, critical_errors: int, lost_edits: int) -> dict[str, bool | None]:
    topics = wiki["faithfulness"]["denominator"]
    return {
        "claim_support": _threshold(wiki["claim_support"], at_least=.95),
        **{field: _threshold(wiki[field], at_least=4) for field in WIKI_FIELDS[2:7]},
        "critical_errors": critical_errors == 0 if topics else None,
        "lost_edits": lost_edits == 0 if topics else None,
    }


def _review_provenance() -> dict[str, str]:
    return {
        "status": "unverified",
        "rating_source": "supplied_csv",
        "explanation": "Thresholds apply to supplied ratings. Sample origin and human review are unverified.",
    }


def _validate_digest(record: dict, field: str, *, required: bool = False) -> None:
    if field not in record:
        if required:
            raise ValueError(f"missing {field} in review manifest")
        return
    digest = record[field]
    if not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
        raise ValueError(f"invalid {field} in review manifest")


def _manifest_samples(manifest: object) -> dict[str, list[dict]]:
    if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] != 1 or not isinstance(manifest.get("seed"), str)):
        raise ValueError("not a quality review manifest")
    samples = manifest.get("samples")
    if (not isinstance(samples, dict) or not {"summary", "wiki"}.issubset(samples)
            or samples.keys() - SAMPLE_IDENTITIES.keys()):
        raise ValueError("invalid review samples")
    _validate_digest(manifest, "retrieval_sha256")
    for kind, items in samples.items():
        _validate_unique(kind, items, *SAMPLE_IDENTITIES[kind])
        for sample in items:
            _validate_digest(sample, "sha256")
            _validate_digest(sample, "raw_sha256")
    if "answers" in samples:
        _validate_query_labels(samples["answers"])
    return samples


def _source_root(path: Path | None, option: str) -> Path:
    if path is None:
        raise ValueError(f"source revalidation requires {option}")
    try:
        root = path.expanduser().resolve(strict=True)
        if root.is_dir():
            return root
    except (OSError, RuntimeError):
        pass
    raise ValueError(f"{option} must be an existing directory")


def _source_file(root: Path, name: str, kind: str) -> Path:
    relative = Path(name)
    windows = PureWindowsPath(name)
    if relative.is_absolute() or windows.anchor or ".." in relative.parts or ".." in windows.parts:
        raise ValueError(f"unsafe {kind} review source")
    if any(":" in part for part in windows.parts):
        raise ValueError(f"unsafe {kind} review source")
    try:
        path = (root / relative).resolve(strict=True)
        if path.is_relative_to(root) and path.is_file():
            return path
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"missing or unsafe {kind} review source") from exc
    raise ValueError(f"missing or unsafe {kind} review source")


def _verify_artifact_sources(
    root: Path, samples: list[dict], *, kind: str, field: str, digest_field: str, scope: tuple[str, ...] = ()
) -> None:
    seen: set[Path] = set()
    for sample in samples:
        _validate_digest(sample, digest_field, required=True)
        path = _source_file(root, sample[field], kind)
        if scope and not is_safe_project_artifact_path(path, root, *scope):
            raise ValueError(f"unsafe {kind} review source")
        if kind == "wiki" and path.suffix.lower() != ".md":
            raise ValueError("invalid wiki review source")
        if path in seen:
            raise ValueError(f"duplicate {kind} review source")
        seen.add(path)
        try:
            with path.open("rb") as stream:
                fingerprint = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError as exc:
            raise ValueError(f"unable to read {kind} review source") from exc
        if fingerprint != sample[digest_field].lower():
            raise ValueError(f"{kind} review source changed")


def _verify_review_sources(
    manifest: dict, samples: dict[str, list[dict]], project_root: Path | None, wiki_root: Path | None,
    retrieval_report: Path | None,
) -> dict:
    if project_root is None and wiki_root is None and retrieval_report is None:
        return {"status": "unchecked"}
    if not any(samples.values()):
        raise ValueError("source revalidation requires some review samples")
    scopes = []
    if samples["summary"]:
        root = _source_root(project_root, "--project-root")
        _verify_artifact_sources(root, samples["summary"], kind="summary", field="artifact", digest_field="sha256",
                                 scope=("data", "exports", "summaries"))
        _verify_artifact_sources(root, samples["summary"], kind="raw export", field="raw", digest_field="raw_sha256",
                                 scope=("data", "exports"))
        scopes.append("summary")
    if samples["wiki"]:
        root = _source_root(wiki_root, "--wiki-root")
        _verify_artifact_sources(root, samples["wiki"], kind="wiki", field="artifact", digest_field="sha256")
        scopes.append("wiki")
    if samples.get("answers"):
        if retrieval_report is None:
            raise ValueError("source revalidation requires --retrieval-report")
        _validate_digest(manifest, "retrieval_sha256", required=True)
        try:
            report_path = retrieval_report.expanduser().resolve(strict=True)
            if not report_path.is_file():
                raise ValueError("retrieval review source must be a file")
            report_bytes = report_path.read_bytes()
        except (OSError, RuntimeError) as exc:
            raise ValueError("unable to read retrieval review source") from exc
        if hashlib.sha256(report_bytes).hexdigest() != manifest["retrieval_sha256"].lower():
            raise ValueError("retrieval review source changed")
        expected = _answer_samples(report_bytes)
        labels = ("id", "query_id", "category", "split")
        actual = samples["answers"]
        if [[sample.get(field) for field in labels] for sample in actual] != [
            [sample.get(field) for field in labels] for sample in expected
        ]:
            raise ValueError("retrieval query labels differ from the review manifest")
        scopes.append("answers")
    return {"status": "verified_unchanged", "scopes": scopes}


def score_review(
    directory: Path, *, project_root: Path | None = None, wiki_root: Path | None = None,
    retrieval_report: Path | None = None,
) -> dict[str, Any]:
    manifest_bytes = (directory / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    samples = _manifest_samples(manifest)
    source_integrity = _verify_review_sources(manifest, samples, project_root, wiki_root, retrieval_report)
    sessions = _scores(directory, "summary", SUMMARY_FIELDS, samples["summary"])
    pages = _scores(directory, "wiki", WIKI_FIELDS, samples["wiki"])
    unfinished = [s for s in sessions if s["actual_state"] in {"active", "blocked"} and s["expected_next"]]
    result = {
        "seed": manifest["seed"],
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "review_provenance": _review_provenance(),
        "source_integrity": source_integrity,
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
    summary = result["summary"]
    summary["state_counts"] = {state: sum(row["actual_state"] == state for row in sessions) for state in sorted(STATES)}
    summary["acceptance"] = _acceptance(
        _review_coverage(summary["reviewed"], SUMMARY_MINIMUM),
        {
            "decision_recall": _threshold(summary["decision_recall"], at_least=.90),
            "next_step_miss": _threshold(summary["next_step_miss"], at_most=.20),
            "invented_next_on_completed": _threshold(summary["invented_next_on_completed"], at_most=0),
            "unsupported_completion": _threshold(summary["unsupported_completion"], at_most=0),
        },
    )
    wiki = result["wiki"]
    wiki["acceptance"] = _acceptance(
        _review_coverage(wiki["reviewed"], WIKI_MINIMUM),
        _wiki_thresholds(
            wiki,
            critical_errors=wiki["critical_errors"]["numerator"],
            lost_edits=wiki["lost_edits"]["numerator"],
        ),
    )
    if "answers" in samples:
        answers = _scores(directory, "answers", ("wrong_confirmation",), samples["answers"])
        by_id = {row["id"]: row["wrong_confirmation"] for row in answers}
        holdout = [row for row in samples["answers"] if row.get("split") == "holdout"]
        holdout_scores = [by_id[row["id"]] for row in holdout if row["id"] in by_id]
        no_answer_scores = [
            by_id[row["id"]] for row in holdout
            if row["id"] in by_id and row["category"] in NO_ANSWER_CATEGORIES
        ]
        holdout_reviewed = _ratio(len(holdout_scores), len(holdout))
        holdout_wrong = _ratio(sum(holdout_scores), len(holdout_scores))
        no_answer_wrong = _ratio(sum(no_answer_scores), len(no_answer_scores))
        result["answers"] = {
            "retrieval_sha256": manifest.get("retrieval_sha256"),
            "review_evidence": "Ratings require separately generated answers and comparison with labelled evidence.",
            "reviewed": _ratio(len(answers), len(samples["answers"])),
            "wrong_confirmation": _ratio(sum(a["wrong_confirmation"] for a in answers), len(answers)),
            "holdout": {
                "reviewed": holdout_reviewed,
                "wrong_confirmation": holdout_wrong,
                "wrong_confirmation_no_answer": no_answer_wrong,
            },
            "acceptance": _acceptance(
                _review_coverage(holdout_reviewed, HOLDOUT_MINIMUM),
                {
                    "wrong_confirmation": _threshold(holdout_wrong, at_most=0),
                    "wrong_confirmation_no_answer": _threshold(no_answer_wrong, at_most=0),
                },
            ),
        }
    return result


def prepare_wiki_comparison(
    before_wiki: Path, after_wiki: Path, output: Path, *, seed: str, topics: int = WIKI_MINIMUM,
) -> dict:
    """Freeze matching pages for a paired human review; blank scores stay unknown."""
    before_wiki, after_wiki, output = before_wiki.resolve(), after_wiki.resolve(), output.resolve()
    if output.is_relative_to(before_wiki) or output.is_relative_to(after_wiki):
        raise ValueError("choose a private directory outside both wikis")
    before = {p.relative_to(before_wiki).as_posix(): p for p in collect_durable_wiki_pages(before_wiki) if p.is_file()}
    after = {p.relative_to(after_wiki).as_posix(): p for p in collect_durable_wiki_pages(after_wiki) if p.is_file()}
    selected = _sample({"wiki": [{"artifact": name} for name in before.keys() & after.keys()]}, topics, seed)
    inventory = {
        "distinct_roots": before_wiki != after_wiki,
        "missing_after_paths": sorted(before.keys() - after.keys()),
    }
    manifest = {"schema_version": "wiki_comparison_v1", "seed": seed, "samples": [],
                "conditions": {"matching": "same relative durable page path", "topics": topics,
                               "topic_inventory": inventory},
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
    return {
        "topics": topics, "paired_rows": topics * 2, "seed": seed, "human_verified": False,
        "topic_inventory": inventory,
    }


def score_wiki_comparison(directory: Path) -> dict:
    directory = directory.resolve()
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != "wiki_comparison_v1":
        raise ValueError("not a paired wiki comparison")
    _validate_unique("paired wiki", manifest["samples"], "topic")
    expected = {(item["id"], stage) for item in manifest["samples"] for stage in ("before", "after")}
    snapshots = set()
    for item in manifest["samples"]:
        for stage in ("before", "after"):
            snapshot = (directory / item[stage]["snapshot"]).resolve()
            if snapshot in snapshots:
                raise ValueError("duplicate review snapshot")
            if not snapshot.is_relative_to(directory) or _digest(snapshot) != item[stage]["sha256"]:
                raise ValueError("review snapshot changed")
            snapshots.add(snapshot)
    scores = {"before": {}, "after": {}}
    for row in _review_rows(directory, "wiki-paired", ("id", "stage", *WIKI_FIELDS, "evidence_refs")):
        key = row["id"], row["stage"]
        if key not in expected:
            raise ValueError("unknown or duplicate paired review row")
        expected.remove(key)
        if not any(row[f] for f in WIKI_FIELDS):
            continue
        if not all(row[f] for f in WIKI_FIELDS) or not row["evidence_refs"]:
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
    conditions = manifest.get("conditions", {})
    inventory = conditions.get("topic_inventory", {}) if isinstance(conditions, dict) else None
    if not isinstance(inventory, dict):
        raise ValueError("invalid paired wiki topic inventory")
    distinct_roots = inventory.get("distinct_roots")
    missing_after_paths = inventory.get("missing_after_paths")
    if distinct_roots is not None and not isinstance(distinct_roots, bool):
        raise ValueError("invalid paired wiki root comparison")
    if missing_after_paths is not None and (
        not isinstance(missing_after_paths, list)
        or any(not isinstance(path, str) or not path.strip() for path in missing_after_paths)
    ):
        raise ValueError("invalid paired wiki topic inventory")
    result = {"seed": manifest["seed"], "manifest_sha256": _digest(directory / "manifest.json"),
              "review_provenance": _review_provenance(), "topics": len(manifest["samples"]),
              "paired_reviewed": len(paired), "stages": {},
              "topic_inventory": {"distinct_roots": distinct_roots, "missing_after_paths": missing_after_paths}}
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
    result["acceptance"] = _acceptance(
        {
            **_review_coverage(_ratio(len(paired), len(manifest["samples"])), WIKI_MINIMUM),
            "distinct_roots": distinct_roots,
            "before_topics_present_after": not missing_after_paths if missing_after_paths is not None else None,
        },
        _wiki_thresholds(after, critical_errors=after["critical_errors"], lost_edits=after["lost_edits"]),
    )
    result["acceptance_passed"] = result["acceptance"]["status"] == "passed"
    return result
