"""Compare full and incremental writes on synthetic data without calling a model."""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from agent_context_substrate.wiki_compile import build_draft
from agent_context_substrate.wiki_evidence import Note, TopicEvidence
from agent_context_substrate.wiki_incremental import IncrementalWriter
from agent_context_substrate.wiki_topics import WikiTopic


class FixtureWriter:
    """Render records mechanically, checking each value against the supplied excerpts."""

    def __init__(self, evidence, encodings=None):
        self.evidence = evidence
        self.bytes = 0
        self.calls = []
        self.encodings = encodings or {}
        self.tokens = {name: 0 for name in self.encodings}

    def __call__(self, prompt, schema, label):
        self.calls.append(label)
        fields = (prompt, json.dumps(schema, ensure_ascii=False))
        self.bytes += sum(len(text.encode()) for text in fields)
        for name, encoding in self.encodings.items():
            self.tokens[name] += sum(len(encoding.encode_ordinary(text)) for text in fields)
        if label == "wiki check":
            results = []
            excerpts = prompt.partition("EXCERPTS\n")[2]
            for number, claim in re.findall(r"### (\d+)\nCLAIM: ([^\n]+)", prompt):
                results.append({"id": int(number), "verdict": "supported" if claim in excerpts else "unsupported"})
            return {"results": results}
        assert label == "wiki page"

        def sentence(note):
            assert note.fact in prompt
            return {"text": note.fact, "notes": [note.number]}

        def section(note):
            return {
                "heading": f"Section {note.number}",
                "blocks": [{"kind": "paragraph", "sentences": [sentence(note)], "rows": [], "header": []}],
            }

        notes = self.evidence.notes
        if prompt.startswith("Rewrite only"):
            return {"sections": [section(note) for note in notes[1:] if note.fact in prompt]}
        return {
            "definition": sentence(notes[0]),
            "summary": [sentence(notes[0])],
            "sections": [section(note) for note in notes[1:]],
            "terms": [],
        }


def sample(root, number, *, changed_notes=(4,), encodings=None):
    name = f"Station {number:02}"
    topic = WikiTopic(name, "Station configuration", (name,))
    notes = []
    for i in range(1, 7):
        text = f"{name} uses a limit of {number * 10 + i} on channel {i}."
        notes.append(Note(i, text, text, text, "2026-01-01", "user", f"session-{number}-{i}", "durable"))
    evidence = TopicEvidence(name, notes)

    def run(store, previous=None, incremental=True):
        model = FixtureWriter(store, encodings)
        call = (
            IncrementalWriter(model, root, topic, store, identity="fixture-v1", language="en", other_pages=[])
            if incremental
            else model
        )
        draft = build_draft(topic, store, other_pages=[], llm=call, language="en", previous=previous, workers=1)
        if incremental:
            call.finish(draft)
        return draft, model, getattr(call, "mode", "full")

    original, cold, _ = run(evidence)
    updated = deepcopy(evidence)
    for index in changed_notes:
        changed = updated.notes[index - 1]
        changed.fact = changed.quote = changed.context = f"{name} now uses a limit of 300 on channel {index}."
    full, baseline, _ = run(updated, original, False)
    partial, candidate, mode = run(updated, original)
    if (
        full.body != partial.body
        or full.claim_sources != partial.claim_sources
        or full.removed
        or partial.removed
        or any(note.fact not in partial.body for note in updated.notes)
        or any(notes[index - 1].fact in partial.body for index in changed_notes)
    ):
        raise ValueError("different or unsupported content")
    return (
        {
            "topic": name,
            "cold_bytes": cold.bytes,
            "full_bytes": baseline.bytes,
            "incremental_bytes": candidate.bytes,
            **({"estimated_input_tokens": {
                name: {"full": baseline.tokens[name], "incremental": candidate.tokens[name]}
                for name in encodings
            }} if encodings else {}),
            "mode": mode,
            "matching_body_and_sources": True,
        },
        full,
        partial,
    )


def sweep(root: Path, encodings: dict) -> dict:
    """Change one through five sections, then change only the shared definition."""
    cases = []
    order = (4, 3, 5, 2, 6)
    for changes in [order[:n] for n in range(1, 6)] + [(1,)]:
        # Isolate each scenario's prior version and all fact-check checkpoints.
        folder = root / f"case-{len(cases)}"
        rows = [sample(folder, i, changed_notes=changes, encodings=encodings)[0] for i in range(1, 11)]
        expected_mode = "full" if 1 in changes or len(changes) == len(order) else "sections"
        if any(row["mode"] != expected_mode for row in rows):
            raise ValueError("Unexpected incremental writer fallback")
        totals = {key: sum(row[key] for row in rows) for key in ("full_bytes", "incremental_bytes")}
        tokens = {}
        for name in encodings:
            sums = {
                mode: sum(row["estimated_input_tokens"][name][mode] for row in rows)
                for mode in ("full", "incremental")
            }
            tokens[name] = {**sums, "reduction": 1 - sums["incremental"] / sums["full"]}
        cases.append({
            "changed_notes": list(changes), "mode": expected_mode, "topics": len(rows),
            "matching_body_and_sources": sum(row["matching_body_and_sources"] for row in rows),
            **totals, "prompt_byte_reduction": 1 - totals["incremental_bytes"] / totals["full_bytes"],
            "estimated_input_tokens": tokens,
        })
    return {
        "fixture": "synthetic, five sections and one shared definition per topic",
        "counted": "writing and checking prompts plus JSON schemas, encoded separately, excluding cold build",
        "measured_model_tokens": None, "cache_read_tokens": None, "total_cost": None, "human_quality": None,
        "cases": cases,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--output", type=Path, help="New folder for synthetic comparison copies")
    mode.add_argument("--sweep", action="store_true", help="Vary the number and location of changes")
    parser.add_argument("--estimate-input", action="store_true",
                        help="Use tiktoken with --sweep. May download public vocabularies on first use.")
    args = parser.parse_args()
    if args.estimate_input and not args.sweep:
        parser.error("--estimate-input requires --sweep")
    if args.sweep:
        encodings = {}
        if args.estimate_input:
            try:
                import tiktoken
            except ImportError:
                parser.error("--estimate-input requires the optional tiktoken package")
            encodings = {name: tiktoken.get_encoding(name) for name in ("o200k_base", "cl100k_base")}
        with TemporaryDirectory() as tmp:
            report = sweep(Path(tmp), encodings)
        if encodings:
            report["tiktoken_version"] = tiktoken.__version__
        print(json.dumps(report, indent=2))
        return
    if args.output:
        args.output.mkdir(parents=True, exist_ok=False)
        for side in ("full", "incremental"):
            (args.output / side).mkdir()
    rows = []
    with TemporaryDirectory() as tmp:
        for number in range(1, 11):
            result, full, partial = sample(Path(tmp), number)
            rows.append(result)
            if args.output:
                for side, draft in (("full", full), ("incremental", partial)):
                    (args.output / side / f"{draft.page}.md").write_text(draft.body, encoding="utf-8")
    totals = {key: sum(row[key] for row in rows) for key in ("cold_bytes", "full_bytes", "incremental_bytes")}
    print(
        json.dumps(
            {
                "fixture": "synthetic, one changed section per topic",
                "topics": len(rows),
                **totals,
                "prompt_byte_reduction": 1 - totals["incremental_bytes"] / totals["full_bytes"],
                "measured_model_tokens": None,
                "human_quality": None,
                "rows": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
