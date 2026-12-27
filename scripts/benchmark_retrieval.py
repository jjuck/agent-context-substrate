"""Evaluate trusted local ACS wheels on 0B using this checkout's evaluator.

Single wheel: --wheel WHEEL --expect-sha256 SHA [--verify-baseline].
Paired: --reference-wheel WHEEL --reference-sha256 SHA --candidate-wheel WHEEL
--candidate-sha256 SHA. Both modes also require --split and --output.

Paired mode defaults to eight repeats. Compare the corresponding reference/
and candidate/ JSON reports with compare_retrieval_eval.py --same-host.
The measured unit remains one search call including the first call. Every
paired observation records [route, query ID, zero-based repeat, first build].
Snapshot setup, barriers, and report exchange are outside search timing.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
from multiprocessing import get_context
from pathlib import Path
import sqlite3
import sys
import tempfile
from uuid import uuid4
import zipfile


ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "tests/fixtures/retrieval_eval_0b"
EVALUATOR = ROOT / "src/agent_context_substrate/retrieval_eval.py"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_wheel(wheel: Path, expected: str) -> None:
    if wheel.suffix != ".whl" or digest(wheel) != expected.casefold():
        raise ValueError("Supply a local .whl file and its matching SHA-256.")
    if not zipfile.is_zipfile(wheel):
        raise ValueError("Invalid wheel archive.")


def load_evaluator(wheel: Path, expected: str, evaluator_sha: str):
    check_wheel(wheel, expected)
    evaluator_source = EVALUATOR.read_bytes()
    if hashlib.sha256(evaluator_source).hexdigest() != evaluator_sha:
        raise ValueError("Evaluator source changed before loading.")
    sys.path.insert(0, str(wheel))
    name = "agent_context_substrate.acceptance_eval"
    spec = importlib.util.spec_from_file_location(name, EVALUATOR)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    exec(compile(evaluator_source, str(EVALUATOR), "exec"), module.__dict__)
    for key, loaded in sys.modules.copy().items():
        if key != name and key.split(".")[0] == "agent_context_substrate":
            if wheel not in Path(loaded.__file__).parents:
                raise ValueError(f"{key} was not loaded from the selected wheel.")
    return module


def _evaluate(evaluator, wheel_sha, evaluator_sha, corpus, split, backend, repeats, repeat_hook=None):
    report = evaluator.run_retrieval_eval(
        corpus, split=split, backend=backend, repeats=repeats, compare_recent=True, repeat_hook=repeat_hook,
    )
    report["conditions"].update(wheel_sha256=wheel_sha, evaluator_sha256=evaluator_sha)
    return report, evaluator.quality_metrics(report)


def _worker(connection, wheel, wheel_sha, evaluator_sha, corpus, split, backend, repeats, scratch):
    # A parent-owned root also allows cleanup after forced worker termination.
    tempfile.tempdir = str(scratch)
    with connection:
        def barrier(phase, route, query, repeat):
            connection.send((phase, route, query, repeat))
            if connection.recv() != "continue":
                raise RuntimeError("Invalid benchmark supervisor message.")

        try:
            evaluator = load_evaluator(wheel, wheel_sha, evaluator_sha)
            report, metrics = _evaluate(
                evaluator, wheel_sha, evaluator_sha, corpus, split, backend, repeats, barrier,
            )
            connection.send(("report", report, metrics))
            if connection.recv() != "exit":
                raise RuntimeError("Invalid benchmark supervisor exit message.")
        except Exception as exc:
            connection.send(("error", f"{type(exc).__name__}: {exc}"))


def _receive(connection, role, timeout):
    if not connection.poll(timeout):
        raise TimeoutError(f"Timed out waiting for {role} worker.")
    try:
        message = connection.recv()
    except EOFError:
        raise RuntimeError(f"{role} worker exited before completing the benchmark.") from None
    if message[0] == "error":
        raise RuntimeError(f"{role} worker failed: {message[1]}")
    return message


def _stop(processes, connections):
    for connection in connections.values():
        connection.close()
    for process in processes:
        if process.is_alive():
            process.terminate()
        process.join(timeout=2)
        if process.is_alive():
            process.kill()
            process.join()
        process.close()


def _paired_backend(wheels, evaluator_sha, corpus, split, backend, repeats, timeout, run_id):
    with tempfile.TemporaryDirectory(prefix="acs-paired-retrieval-") as scratch:
        return _paired_workers(wheels, evaluator_sha, corpus, split, backend, repeats, timeout, run_id, Path(scratch))


def _paired_workers(wheels, evaluator_sha, corpus, split, backend, repeats, timeout, run_id, scratch):
    context = get_context("spawn")
    connections, processes = {}, []
    try:
        for role, (wheel, wheel_sha) in wheels.items():
            worker_scratch = scratch / role
            worker_scratch.mkdir()
            connections[role], child = context.Pipe()
            try:
                process = context.Process(
                    target=_worker,
                    args=(child, wheel, wheel_sha, evaluator_sha, corpus, split, backend, repeats, worker_scratch),
                )
                process.start()
                processes.append(process)
            finally:
                child.close()

        waiting = {role: _receive(conn, role, timeout) for role, conn in connections.items()}
        query_order = {}
        pairs = []
        while any(message[0] == "before" for message in waiting.values()):
            before = waiting["reference"]
            if before != waiting["candidate"]:
                raise RuntimeError("Paired workers reached different searches.")
            _, route, query, repeat = before
            ordinal = query_order.setdefault(query, len(query_order))
            order = ("reference", "candidate")
            if (ordinal + repeat + (route == "recent_only")) % 2:
                order = tuple(reversed(order))
            for role in order:
                conn = connections[role]
                conn.send("continue")
                if _receive(conn, role, timeout) != ("after", route, query, repeat):
                    raise RuntimeError(f"{role} worker did not complete its assigned search.")
            pairs.append([route, query, repeat, order[0]])
            # Both workers have finished timing and are parked. Resume one at
            # a time so postprocessing and stage setup finish before either
            # worker starts the next measured search.
            for role, conn in connections.items():
                conn.send("continue")
                waiting[role] = _receive(conn, role, timeout)

        if not pairs or any(message[0] != "report" for message in waiting.values()):
            raise RuntimeError("Paired workers did not finish with both evaluation reports.")
        for conn in connections.values():
            conn.send("exit")
        for process in processes:
            process.join(timeout=timeout)
            if process.exitcode != 0:
                raise RuntimeError("Benchmark worker did not exit cleanly.")
    finally:
        _stop(processes, connections)

    reports = {role: (message[1], message[2]) for role, message in waiting.items()}
    reference, candidate = (reports[role][0]["conditions"] for role in ("reference", "candidate"))
    if {k: v for k, v in reference.items() if k != "wheel_sha256"} != {
        k: v for k, v in candidate.items() if k != "wheel_sha256"
    }:
        raise ValueError("Paired workers did not evaluate identical input, settings and runtime.")
    pairing = {
        "schema_version": 1,
        "run_id": run_id,
        "reference_wheel_sha256": reference["wheel_sha256"],
        "candidate_wheel_sha256": candidate["wheel_sha256"],
        "observations": pairs,
    }
    for report, _ in reports.values():
        report["conditions"]["pairing"] = pairing
    return reports


def _write_report(report, metrics, split, backend, path):
    path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    frozen = json.loads((CORPUS / f"baseline.{backend}.{split}.json").read_text(encoding="utf-8"))
    drift = report["differing_repeat_query_ids"] or report["recent_only"]["differing_repeat_query_ids"]
    return {
        "matches_frozen_metrics": metrics == frozen, "latency_ms": report["latency_ms"],
        "stable": not drift, "report_sha256": digest(path),
    }


def _metadata(split, repeats, evaluator_sha):
    return {"evaluator_sha256": evaluator_sha, "sqlite": sqlite3.sqlite_version, "split": split, "repeats": repeats}


def _single(args, evaluator_sha):
    wheel = args.wheel.resolve(strict=True)
    wheel_sha = args.expect_sha256.casefold()
    repeats = args.repeats if args.repeats is not None else 7
    evaluator = load_evaluator(wheel, wheel_sha, evaluator_sha)
    args.output.mkdir(parents=True, exist_ok=False)
    run = dict(_metadata(args.split, repeats, evaluator_sha), wheel_sha256=wheel_sha)
    for backend in ("lexical", "hybrid"):
        report, metrics = _evaluate(evaluator, wheel_sha, evaluator_sha, CORPUS, args.split, backend, repeats)
        run[backend] = _write_report(report, metrics, args.split, backend, args.output / f"{backend}.json")
    if digest(wheel) != wheel_sha:
        raise ValueError("Evaluated wheel changed during the benchmark.")
    return run, list(run[k] for k in ("lexical", "hybrid")), args.verify_baseline, run


def _paired(args, evaluator_sha):
    wheels = {
        "reference": (args.reference_wheel.resolve(strict=True), args.reference_sha256.casefold()),
        "candidate": (args.candidate_wheel.resolve(strict=True), args.candidate_sha256.casefold()),
    }
    for wheel, sha in wheels.values():
        check_wheel(wheel, sha)
    if wheels["reference"][1] == wheels["candidate"][1]:
        raise ValueError("Reference and candidate must identify distinct wheels.")
    if args.output.exists():
        raise FileExistsError("Choose a new paired output directory.")
    repeats = args.repeats if args.repeats is not None else 8
    run_id = uuid4().hex
    query_sha = digest(CORPUS / "queries.jsonl")
    reports = {
        backend: _paired_backend(
            wheels, evaluator_sha, CORPUS, args.split, backend, repeats, args.turn_timeout, run_id,
        )
        for backend in ("lexical", "hybrid")
    }
    if digest(EVALUATOR) != evaluator_sha or digest(CORPUS / "queries.jsonl") != query_sha:
        raise ValueError("Evaluator or queries changed during paired measurement.")
    for role, (wheel, sha) in wheels.items():
        if digest(wheel) != sha:
            raise ValueError(f"{role} wheel changed during paired measurement.")
        for group in reports.values():
            if group[role][0]["conditions"]["query_sha256"] != query_sha:
                raise ValueError("Workers evaluated inconsistent queries.")
    # Also reject corpus drift across the two backends in this invocation.
    lexical_snapshot = reports["lexical"]["reference"][0]["conditions"]["snapshots"]
    hybrid_snapshot = reports["hybrid"]["reference"][0]["conditions"]["snapshots"]
    if lexical_snapshot != hybrid_snapshot:
        raise ValueError("Snapshot changed between backends.")
    args.output.mkdir(parents=True, exist_ok=False)
    run = dict(_metadata(args.split, repeats, evaluator_sha), paired_run_id=run_id)
    all_results = []
    for role, (_, sha) in wheels.items():
        (args.output / role).mkdir()
        run[role] = {"wheel_sha256": sha}
        for backend, members in reports.items():
            report, metrics = members[role]
            result = _write_report(report, metrics, args.split, backend, args.output / role / f"{backend}.json")
            run[role][backend] = result
            all_results.append(result)
    return run, all_results, True, run["reference"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, help="Trusted single wheel to execute")
    parser.add_argument("--expect-sha256")
    parser.add_argument("--reference-wheel", type=Path)
    parser.add_argument("--reference-sha256")
    parser.add_argument("--candidate-wheel", type=Path)
    parser.add_argument("--candidate-sha256")
    parser.add_argument("--split", choices=("development", "holdout"), required=True)
    parser.add_argument("--repeats", type=int, help="Default: eight paired repeats or seven single-wheel repeats")
    parser.add_argument("--output", type=Path, required=True, help="New directory for full reports")
    parser.add_argument("--verify-baseline", action="store_true", help="Require exact agreement with frozen 0B metrics")
    parser.add_argument("--turn-timeout", type=float, default=120, help="Paired worker timeout in seconds")
    args = parser.parse_args()
    if args.repeats is not None and args.repeats < 1:
        parser.error("repeats must be positive")
    if not math.isfinite(args.turn_timeout) or args.turn_timeout <= 0:
        parser.error("turn timeout must be positive and finite")
    paired_flags = (args.reference_wheel, args.reference_sha256, args.candidate_wheel, args.candidate_sha256)
    paired = any(paired_flags)
    if paired:
        if not all(paired_flags) or args.wheel or args.expect_sha256:
            parser.error("supply both paired wheels and SHA-256 values without single-wheel arguments")
    elif not (args.wheel and args.expect_sha256):
        parser.error("supply a trusted wheel and SHA-256 or use paired mode")
    try:
        mode = _paired if paired else _single
        run, statuses, verify, baseline = mode(args, digest(EVALUATOR))
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        parser.error(str(exc))
    result = json.dumps(run, indent=2)
    (args.output / "run.json").write_text(result, encoding="utf-8")
    print(result)
    if not all(status["stable"] for status in statuses):
        print("Repeated searches returned different evidence. See differing_repeat_query_ids.", file=sys.stderr)
        return 1
    if verify and not all(baseline[k]["matches_frozen_metrics"] for k in ("lexical", "hybrid")):
        print("Reference metrics differ from the frozen baseline.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
