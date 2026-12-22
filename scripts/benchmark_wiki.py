"""Offline comparison of full and incremental writes. Counts prompt bytes, never provider tokens."""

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

    def __init__(self, evidence):
        self.evidence = evidence
        self.bytes = 0
        self.calls = []

    def __call__(self, prompt, schema, label):
        self.calls.append(label)
        self.bytes += len(prompt.encode()) + len(json.dumps(schema, ensure_ascii=False).encode())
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


def sample(root, number):
    name = f"Station {number:02}"
    topic = WikiTopic(name, "Station configuration", (name,))
    notes = []
    for i in range(1, 7):
        text = f"{name} uses a limit of {number * 10 + i} on channel {i}."
        notes.append(Note(i, text, text, text, "2026-01-01", "user", f"session-{number}-{i}", "durable"))
    evidence = TopicEvidence(name, notes)

    def run(store, previous=None, incremental=True):
        model = FixtureWriter(store)
        call = (
            IncrementalWriter(model, root, topic, store, identity="fixture-v1", language="en", other_pages=[])
            if incremental
            else model
        )
        draft = build_draft(topic, store, other_pages=[], llm=call, language="en", previous=previous, workers=1)
        if incremental:
            call.finish(draft)
        return draft, model.bytes, getattr(call, "mode", "full")

    original, cold, _ = run(evidence)
    updated = deepcopy(evidence)
    changed = updated.notes[3]
    changed.fact = changed.quote = changed.context = f"{name} now uses a limit of 300 on channel 4."
    full, baseline, _ = run(updated, original, False)
    partial, candidate, mode = run(updated, original)
    if (
        full.body != partial.body
        or full.claim_sources != partial.claim_sources
        or full.removed
        or partial.removed
        or changed.fact not in partial.body
        or notes[3].fact in partial.body
    ):
        raise ValueError("different or unsupported content")
    return (
        {
            "topic": name,
            "cold_bytes": cold,
            "full_bytes": baseline,
            "incremental_bytes": candidate,
            "mode": mode,
            "matching_body_and_sources": True,
        },
        full,
        partial,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, help="New folder for synthetic comparison copies")
    args = parser.parse_args()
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
