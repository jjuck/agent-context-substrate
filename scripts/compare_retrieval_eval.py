"""Compare complete offline eval-retrieval --json reports for the redesign goals.

Use the same explicit --split, --backend (lexical or hybrid), query file, local
synthetic corpus, character budget, and repeats in the reference and candidate
builds. Leave query expansion disabled. Then run:

    python scripts/compare_retrieval_eval.py old.json new.json --same-host

Pass --timing-reference old-local.json to use a separate full timing report.
Only assert --same-host for runs on the same host, with the same interpreter and
SQLite build, under comparable load and cache conditions. A frozen 0B metrics
file lacks counts and input identity, so use a full report from the baseline
build. Reports can be compared for quality alone by leaving off --same-host.

Paired reports must identify the two wheels and record the same complete
schedule from one benchmark run. Paired and single-wheel reports cannot mix.

Exit 0 means all measured gates passed, 1 means a measured gate failed, and 2
means an incomplete or invalid comparison. Neither evidence matches nor empty
results measure the accuracy of generated answers.
"""

from __future__ import annotations

import argparse
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import re


CONFIG_KEYS = ("backend", "split", "query_sha256", "expansion", "context_chars", "context_tokens", "answer_generation")
TIMING_KEYS = ("python", "sqlite", "machine", "system", "processor", "latency_scope", "repeats")
COUNT_KEYS = ("recall@5", "recall@10", "full_recall@5", "full_recall@10", "mrr", "abstain_accuracy", "forbidden_rate@10")
SHA256 = re.compile(r"[0-9a-f]{64}")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _nonnegative_int(value) -> bool:
    return type(value) is int and value >= 0


def _number(value) -> bool:
    return type(value) in {int, float} and math.isfinite(value)


def _sha256(value) -> bool:
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def _inputs(report: dict) -> dict:
    conditions = report["conditions"]
    supported = {*CONFIG_KEYS, *TIMING_KEYS, "snapshots", "recent_only", "wrong_answer_confirmation",
                 "wheel_sha256", "evaluator_sha256", "pairing"}
    _require(not conditions.keys() - supported, "unsupported evaluation conditions")
    identity = {key: conditions[key] for key in CONFIG_KEYS}
    if "wheel_sha256" in conditions or "evaluator_sha256" in conditions:
        _require(_sha256(conditions.get("wheel_sha256")) and _sha256(conditions.get("evaluator_sha256")),
                 "invalid wheel or evaluator fingerprint")
        identity["evaluator_sha256"] = conditions["evaluator_sha256"]
    _require(report.get("differing_repeat_query_ids") == [], "missing repeat check or unstable ranked evidence")
    if "recent_only" in conditions:
        _require(report["recent_only"].get("differing_repeat_query_ids") == [],
                 "missing repeat check or unstable recent-only evidence")
    _require(identity["split"] in {"development", "holdout"}, "an explicit split is required")
    _require(identity["backend"] in {"lexical", "hybrid"}, "an explicit lexical or hybrid backend is required")
    _require(identity["expansion"] == "disabled" and "expansion" not in report, "disable query expansion")
    _require(identity["answer_generation"] == "not_run"
             and conditions["wrong_answer_confirmation"] == "unmeasured_requires_answer_review",
             "use an offline retrieval-only report")
    _require(_nonnegative_int(identity["context_chars"]) and identity["context_chars"] > 0
             and identity["context_tokens"] == "unmeasured; chars/4 estimate only", "invalid context budget")
    _require(_sha256(identity["query_sha256"]), "invalid query fingerprint")

    snapshots = conditions["snapshots"]
    _require(isinstance(snapshots, list) and bool(snapshots), "snapshot identity is missing")
    identity["snapshots"] = []
    for snapshot in snapshots:
        cutoff = snapshot["cutoff_exclusive"]
        files = snapshot["files"]
        _require((cutoff is None or (isinstance(cutoff, str) and bool(cutoff.strip())))
                 and _nonnegative_int(snapshot["excluded"])
                 and snapshot["unknown_time_policy"] == ("legacy_unbounded" if cutoff is None else "exclude")
                 and isinstance(files, list), "invalid snapshot conditions")
        _require(all(_sha256(row["path_sha256"]) and _sha256(row["sha256"]) for row in files),
                 "invalid snapshot file fingerprints")
        _require(len({row["path_sha256"] for row in files}) == len(files)
                 and snapshot["sha256"] == _digest(json.dumps(files, sort_keys=True).encode()),
                 "snapshot fingerprint does not match its files")
        identity["snapshots"].append({key: snapshot[key] for key in
                                     ("cutoff_exclusive", "sha256", "excluded", "unknown_time_policy")})
    _require(len({snapshot["cutoff_exclusive"] for snapshot in snapshots}) == len(snapshots),
             "duplicate snapshot cutoff")

    rows = report["per_query"]
    _require(isinstance(rows, list) and _nonnegative_int(report["queries"])
             and len(rows) == report["queries"] > 0, "per-query results are missing")
    queries = []
    for row in rows:
        fields = [row[key] for key in ("id", "task_id", "category", "split")]
        _require(all(isinstance(value, str) and value.strip() for value in fields) and row["split"] == identity["split"],
                 "per-query identity does not match the split")
        ranks = row["ranked_evidence"]
        _require(
            isinstance(ranks, list) and len(ranks) <= 10
            and all(
                isinstance(rank, list) and bool(rank)
                and all(isinstance(ref, str) and ref.strip() for ref in rank)
                and len(set(rank)) == len(rank)
                for rank in ranks
            ),
            "invalid ranked evidence",
        )
        _require(_nonnegative_int(row["context_chars"]) and row["context_chars"] <= identity["context_chars"],
                 "per-query context exceeds the reported budget")
        queries.append(fields)
    _require(len({fields[0] for fields in queries}) == len(queries), "duplicate query IDs")
    identity["query_ids_sha256"] = _digest(json.dumps(queries).encode())
    if "pairing" in conditions:
        _pairing(report)
        identity["measurement_schedule"] = "paired"
    return identity


def _quality(report: dict) -> dict:
    answerable = report["answerable"]
    _require(_nonnegative_int(answerable) and 0 < answerable <= report["queries"], "no answerable denominator")
    counts = {}
    for key in COUNT_KEYS:
        item = report["metric_counts"][key]
        n, d = item["numerator"], item["denominator"]
        _require(_nonnegative_int(d) and (_number(n) if key == "mrr" else _nonnegative_int(n))
                 and 0 <= n <= d, f"invalid exact counts for {key}")
        if key == "abstain_accuracy":
            _require(d == report["queries"] - answerable, "abstention denominator disagrees with query count")
        elif key == "forbidden_rate@10":
            _require(d <= answerable, "forbidden evidence denominator exceeds answerable cases")
        else:
            _require(d == answerable, f"unexpected denominator for {key}")
        if d:
            _require(_number(report[key]) and math.isclose(report[key], n / d, abs_tol=1e-9),
                     f"aggregate metric disagrees with counts for {key}")
        else:
            _require(report.get(key) is None, f"aggregate metric has no denominator for {key}")
        counts[key] = {"numerator": n, "denominator": d}
    values = {key: item["numerator"] for key, item in counts.items()}
    _require(values["recall@5"] <= values["recall@10"]
             and values["full_recall@5"] <= min(values["full_recall@10"], values["recall@5"])
             and values["full_recall@10"] <= values["recall@10"], "recall counts are inconsistent")
    rows = report["per_query"]
    query_ids = {row["id"] for row in rows}
    misses = report["misses"]
    _require(isinstance(misses, list) and all(isinstance(key, str) and key in query_ids for key in misses),
             "invalid per-query misses")
    misses_set = set(misses)
    _require(len(misses) == len(misses_set) == answerable - values["recall@10"], "query misses disagree with counts")
    # The report carries ranks and miss IDs, but not the canonical expected
    # and forbidden evidence. Check structural bounds without scoring labels.
    possible_hits = sum(bool(row["ranked_evidence"]) and row["id"] not in misses_set for row in rows)
    possible_abstentions = sum(not row["ranked_evidence"] and row["id"] not in misses_set for row in rows)
    _require(values["recall@10"] <= possible_hits, "recall counts exceed available ranked evidence")
    _require(values["abstain_accuracy"] <= possible_abstentions, "abstention counts exceed available empty results")
    _require(values["forbidden_rate@10"] <= sum(bool(row["ranked_evidence"]) for row in rows),
             "forbidden hit counts exceed available ranked evidence")
    early = values["recall@5"]
    late = values["recall@10"] - early
    _require(early / 5 + late / 10 - 1e-9 <= values["mrr"] <= early + late / 6 + 1e-9,
             "reciprocal rank disagrees with recall counts")
    review = report["wrong_answer_confirmation"]
    _require(review["status"] == "unmeasured_no_answer_generation" and review["numerator"] is None
             and type(review["denominator"]) is int and review["denominator"] == 0,
             "expected no generated-answer evaluation")
    return counts


def _timing(report: dict) -> dict:
    env = {key: report["conditions"][key] for key in TIMING_KEYS}
    for key in ("python", "sqlite", "machine", "system", "latency_scope"):
        _require(isinstance(env[key], str) and bool(env[key].strip()), f"missing timing environment field {key}")
    # platform.processor() can be empty on Linux. A matching host is asserted separately.
    _require(isinstance(env["processor"], str) and _nonnegative_int(env["repeats"]) and env["repeats"] > 0
             and env["latency_scope"] == "median search only; snapshot/index build and expansion excluded",
             "unsupported timing conditions")
    if "recent_only" in report["conditions"]:
        # The evaluator interleaves these searches, which can change cache behavior.
        env["recent_only"] = report["conditions"]["recent_only"]
    latency = report["latency_ms"]
    p50, p95 = latency["p50"], latency["p95"]
    _require(_number(p50) and _number(p95) and 0 <= p50 <= p95 and p95 > 0, "invalid measured latency")
    return {"environment": env, "p50_ms": p50, "p95_ms": p95}


def _pairing(report: dict) -> dict:
    conditions = report["conditions"]
    pair = conditions["pairing"]
    reference, candidate = (pair[f"{side}_wheel_sha256"] for side in ("reference", "candidate"))
    _require(set(pair) == {"schema_version", "run_id", "reference_wheel_sha256", "candidate_wheel_sha256", "observations"}
             and type(pair["schema_version"]) is int and pair["schema_version"] == 1
             and isinstance(pair["run_id"], str) and re.fullmatch(r"[0-9a-f]{32}", pair["run_id"]) is not None
             and _sha256(reference) and _sha256(candidate) and reference != candidate
             and conditions.get("wheel_sha256") in {reference, candidate}, "invalid benchmark pairing identity")
    repeats = conditions["repeats"]
    routes = ("search", "recent_only") if "recent_only" in conditions else ("search",)
    records = pair["observations"]
    rows = report["per_query"]
    _require(_nonnegative_int(repeats) and repeats > 0 and isinstance(records, list)
             and len(records) == len(rows) * len(routes) * repeats, "incomplete paired observation schedule")
    slots = (
        [route, row["id"], repeat, "candidate" if (i + repeat + offset) % 2 else "reference"]
        for i, row in enumerate(rows) for offset, route in enumerate(routes) for repeat in range(repeats)
    )
    for record, expected in zip(records, slots, strict=True):
        _require(record == expected and type(record[2]) is int, "invalid order in paired observation schedule")
    return pair


def _load(path: Path) -> tuple[dict, str]:
    data = path.read_bytes()
    report = json.loads(data)
    _require(isinstance(report, dict), "expected a full JSON object")
    return report, _digest(data)


def _evidence(report: dict) -> tuple:
    return (
        [(row["ranked_evidence"], row["context_chars"]) for row in report["per_query"]],
        sorted(report["misses"]),
    )


def compare(
    reference: Path, candidate: Path, timing_reference: Path | None, *, same_host: bool,
    expected_reference: str | None = None, expected_candidate: str | None = None,
) -> dict:
    prior, prior_hash = _load(reference)
    current, current_hash = _load(candidate)
    identity = _inputs(current)
    _require(_inputs(prior) == identity, "quality reference input or configuration mismatch")
    old_wheel, new_wheel = (row["conditions"].get("wheel_sha256") for row in (prior, current))
    if old_wheel:
        _require(old_wheel != new_wheel, "reference and candidate identify the same wheel")
    if expected_reference is not None or expected_candidate is not None:
        _require(bool(expected_reference and expected_candidate), "supply both expected wheel fingerprints")
        _require(old_wheel == expected_reference.casefold() and new_wheel == expected_candidate.casefold(),
                 "reference or candidate wheel fingerprint mismatch")
    before, after = _quality(prior), _quality(current)
    _require(all(before[key]["denominator"] == after[key]["denominator"] for key in COUNT_KEYS),
             "quality reference and candidate label counts differ")
    reference_time, timing_hash = (prior, prior_hash) if timing_reference is None else _load(timing_reference)
    if timing_reference is not None:
        _require(_inputs(reference_time) == identity, "timing reference input or configuration mismatch")
        _require(reference_time["conditions"].get("wheel_sha256") == old_wheel,
                 "timing reference wheel differs from the quality reference")
        timing_quality = _quality(reference_time)
        _require(timing_quality == before and _evidence(reference_time) == _evidence(prior),
                 "timing reference quality counts or ranked evidence differ from the quality reference")
    timing = {"reference_sha256": timing_hash, "status": "unmeasured", "reason": "same_host_not_confirmed"}
    if same_host:
        base_timing, new_timing = _timing(reference_time), _timing(current)
        _require(base_timing["environment"] == new_timing["environment"], "timing environment or repeats mismatch")
        old_p95, new_p95 = (Decimal(str(item["p95_ms"])) for item in (base_timing, new_timing))
        timing = {
            "reference_sha256": timing_hash,
            "environment": base_timing["environment"],
            "reference_p95_ms": base_timing["p95_ms"],
            "candidate_p95_ms": new_timing["p95_ms"],
            "status": "pass" if new_p95 * 10 <= old_p95 * 11 else "fail",
        }
        if "pairing" in current["conditions"]:
            pair = current["conditions"]["pairing"]
            _require(reference_time["conditions"]["pairing"] == pair
                     and pair["reference_wheel_sha256"] == old_wheel and pair["candidate_wheel_sha256"] == new_wheel,
                     "paired timing references must come from the matching run and wheel roles")
            timing["pairing"] = {
                "run_id": pair["run_id"],
                "paired_observations": len(pair["observations"]),
                "schedule_sha256": _digest(json.dumps(pair["observations"]).encode()),
            }

    hits = after["recall@5"]["numerator"]
    total = after["recall@5"]["denominator"]
    extra_hits = hits - before["recall@5"]["numerator"]
    restricted = after["forbidden_rate@10"]
    abstain = after["abstain_accuracy"]
    gates = {
        "recall_at_least_70_percent": "pass" if hits * 10 >= total * 7 else "fail",
        "recall_gain_at_least_10_points": "pass" if extra_hits * 10 >= total else "fail",
        "zero_labeled_forbidden_hits_at_10": (
            "unmeasured" if not restricted["denominator"] else "fail" if restricted["numerator"] else "pass"
        ),
        "empty_when_abstention_required": (
            "unmeasured" if not abstain["denominator"]
            else "pass" if abstain["numerator"] == abstain["denominator"] else "fail"
        ),
        "p95_at_most_10_percent_slower": timing["status"],
    }
    verdict = "fail" if "fail" in gates.values() else "incomplete" if "unmeasured" in gates.values() else "pass"
    return {
        "verdict": verdict,
        "conditions": identity,
        "gates": gates,
        "quality_reference": {"sha256": prior_hash, "wheel_sha256": old_wheel, "counts": before},
        "candidate": {"sha256": current_hash, "wheel_sha256": new_wheel, "counts": after},
        "timing": timing,
        "generated_answer_accuracy": "unmeasured",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("reference", type=Path, help="Full quality reference report")
    parser.add_argument("candidate", type=Path, help="Full candidate report")
    parser.add_argument("--timing-reference", type=Path, help="Separate full latency reference report")
    parser.add_argument("--same-host", action="store_true", help="Confirm comparable timing runs on one host")
    parser.add_argument("--expect-reference-sha256", help="Require this trusted reference wheel in the report")
    parser.add_argument("--expect-candidate-sha256", help="Require this trusted candidate wheel in the report")
    args = parser.parse_args()
    try:
        result = compare(args.reference, args.candidate, args.timing_reference, same_host=args.same_host,
                         expected_reference=args.expect_reference_sha256,
                         expected_candidate=args.expect_candidate_sha256)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError) as exc:
        parser.error(f"invalid comparison: {exc}")
    print(json.dumps(result, indent=2))
    return {"pass": 0, "fail": 1, "incomplete": 2}[result["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
