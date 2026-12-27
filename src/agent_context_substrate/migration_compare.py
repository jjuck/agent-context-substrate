"""Read-only evidence reconciliation and isolated migration search comparisons."""

from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from .artifact_archive import ARCHIVE_READ_ERRORS, archive_path_for
from .atom_lifecycle import inactive_atom_refs, lifecycle_ledger_path
from .memory_pointers import SOURCES, _atom_key, _file, _fingerprint, _hit, _id, _instant, _parts, _range, memory_index
from .migration_snapshot import _check_path, _project_id
from .paths import HarnessPaths
from .retrieval import expand_hit, search_knowledge
from .retrieval_atoms import ATOM_SOURCE_PATHS, find_atom_rows
from .retrieval_ids import decode_hit_id
from .session_start import _is_same_or_inside

READ_ERRORS = (ValueError, KeyError, TypeError, AttributeError, OverflowError, RuntimeError, *ARCHIVE_READ_ERRORS)
AVAILABLE = {"ok", "archived"}
LIMIT = 5


class _DuplicateKey(ValueError):
    pass


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _DuplicateKey
    return result


def _opaque(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _local(path: Path) -> Path:
    # Scope checks in the readers also verify ownership. Check redirects before
    # passing the path to readers (notably the lifecycle ledger).
    _check_path(path)
    return path


def _versions(root, project):
    path = _local(root / "data/memory" / (_project_id(project) + ".json"))
    document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    if document["project_id"] != project or document["schema_version"] != 1:
        raise ValueError
    versions = document["versions"]
    if not isinstance(versions, list) or not versions:
        raise ValueError
    previous = None
    for revision, version in enumerate(versions, 1):
        recorded_at = _instant(version["recorded_at"])
        if type(version["revision"]) is not int or version["revision"] != revision:
            raise ValueError
        if previous and recorded_at <= previous:
            raise ValueError
        previous = recorded_at
    return versions


def _check_links(version, diagnostics):
    episodes = version["episodes"]
    tasks = version["tasks"]
    parents = defaultdict(set)
    for task, entry in tasks.items():
        _id(task)
        targets = entry["episodes"]
        if not targets or not set(targets) <= episodes.keys() or not isinstance(entry["title"], str):
            diagnostics.append({"code": "invalid_task_reference", "id": _opaque("task:" + task)})
        if len(set(targets)) != len(targets):
            diagnostics.append({"code": "duplicate_task_reference", "id": _opaque("task:" + task)})
        for target in targets:
            parents[target].add(task)
    for key in episodes.keys() - parents.keys():
        diagnostics.append({"code": "unlinked_episode", "id": _opaque("episode:" + key)})
    nodes = {"task:" + key for key in tasks} | {"episode:" + key for key in episodes}
    seen = set()
    for relation in version.get("relations", []):
        start, end, kind = relation["source"], relation["target"], relation["type"]
        meta = relation["metadata"]
        edge = (start, end, kind)
        proof = meta["evidence"]
        if (
            start not in nodes or end not in nodes or start == end or not start.startswith("task:")
            or kind not in {"continues", "depends_on", "resolved_by"}
            or not end.startswith("episode:" if kind == "resolved_by" else "task:")
            or (proof is not None and proof not in episodes)
            or meta["status"] not in {"active", "proposed", "historical"}
            or meta["basis"] not in {"evidence", "inferred"}
            or (meta["status"] == "active" and (not proof or (meta["basis"] == "inferred" and meta["approved"] is not True)))
        ):
            diagnostics.append({"code": "invalid_relation"})
        if edge in seen:
            diagnostics.append({"code": "duplicate_relation"})
        seen.add(edge)
    return parents


def _ownership_conflict(root, project, version, aliases):
    assigned = {(e["source"], e["session_id"]) for e in version["episodes"].values()}
    for path in (root / "data/memory").glob("*.json"):
        if path.stem == project:
            continue
        for other in _versions(root, path.stem):
            if assigned.intersection((e["source"], e["session_id"]) for e in other["episodes"].values()):
                return True
            for alias in map(_parts, other["aliases"]):
                if any(_is_same_or_inside(alias, here) or _is_same_or_inside(here, alias) for here in aliases):
                    return True
    return False


def _reconcile(root, project, counts, diagnostics):
    """Verify the source bindings of the current revision without touching the index."""
    try:
        versions = _versions(root, project)
    except FileNotFoundError:
        diagnostics.append({"code": "missing_registry"})
        return None, {}, {}
    version = versions[-1]
    episodes = version["episodes"]
    counts.update(episodes=len(episodes), tasks=len(version["tasks"]))
    if not episodes or not version["tasks"] or not version["aliases"]:
        raise ValueError
    aliases = [_parts(alias) for alias in version["aliases"]]
    if _ownership_conflict(root, project, version, aliases):
        diagnostics.append({"code": "project_ownership_conflict"})
    parents = _check_links(version, diagnostics)

    paths = HarnessPaths(project_root=root)
    ledger = _local(lifecycle_ledger_path(paths))
    if ledger.exists():
        # The serving reader tolerates a torn line. A migration cannot silently
        # declare that all approvals were replayed when a ledger row is unreadable.
        for line in ledger.read_text(encoding="utf-8").splitlines():
            if line.strip() and not isinstance(json.loads(line, object_pairs_hook=_unique_fields), dict):
                raise ValueError
    for name in ATOM_SOURCE_PATHS.values():
        _local(root / name)
    inactive = inactive_atom_refs(paths)

    wanted = defaultdict(set)
    references = Counter(ref for episode in episodes.values() for ref in episode["atoms"])
    counts["atom_refs"] = len(references)
    for ref in references:
        kind, _, atom_id = ref.partition(":")
        wanted[kind].add(_id(atom_id))
    catalog = defaultdict(list)
    for kind, ids in wanted.items():
        for row in find_atom_rows(root, kind, list(ids)):
            catalog[f"{kind}:{row['atom_id']}"].append(row)
    for ref in references:
        if len(catalog[ref]) > 1:
            counts["duplicate_ids"] += len(catalog[ref]) - 1
            diagnostics.append({"code": "duplicate_atom_id", "id": _opaque(ref)})

    available = {}
    ranges = Counter()
    active_refs = Counter()
    for key, episode in episodes.items():
        episode_id = _opaque("episode:" + _id(key))
        ranges[episode["source"], episode["session_id"], episode["start"], episode["end"]] += 1
        try:
            directory = root / "data/exports" / SOURCES[episode["source"]]
            source = _local(directory / (_id(episode["session_id"]) + ".json"))
            _local(archive_path_for(source))
            status, rows = _range(root, episode, version["aliases"])
        except PermissionError:
            status, rows = "restricted", []
        except READ_ERRORS:
            status, rows = "unavailable", []
        if not rows:
            counts["missing" if status == "missing" else "unavailable"] += 1
            diagnostics.append({"code": status if status not in AVAILABLE else "missing", "id": episode_id})
            continue
        if _fingerprint(episode, rows) != episode["fingerprint"]:
            counts["unavailable"] += 1
            diagnostics.append({"code": "changed", "id": episode_id})
            continue
        if inactive.intersection(episode["atoms"]):
            counts["withdrawn"] += 1
            detail = expand_hit(_hit(project, key, version["revision"]), project_root=root,
                                wiki_root=root / "wiki", memory_project=project)
            if detail.content or detail.metadata["status"] != "withdrawn":
                diagnostics.append({"code": "withdrawn_evidence_exposed", "id": episode_id})
            continue
        try:
            consistent = all(
                _atom_key(root, ref, episode, rows, catalog=catalog) == fingerprint
                for ref, fingerprint in episode["atoms"].items()
            )
        except READ_ERRORS:
            consistent = False
        if not consistent:
            counts["unavailable"] += 1
            diagnostics.append({"code": "invalid_atom_binding", "id": episode_id})
            continue
        counts["completed"] += 1
        available[key] = rows
        active_refs.update(episode["atoms"].keys())
    counts["duplicate_evidence"] = sum(count - 1 for count in ranges.values())
    if counts["duplicate_evidence"]:
        diagnostics.append({"code": "duplicate_episode_range"})
    for ref, count in active_refs.items():
        if count > 1:
            counts["duplicate_evidence"] += count - 1
            diagnostics.append({"code": "ambiguous_atom_reference", "id": _opaque(ref)})
    return version, available, parents


def _run_reconciliation(root, project):
    counts = dict.fromkeys(
        ("episodes", "tasks", "atom_refs", "completed", "missing", "withdrawn", "unavailable",
         "duplicate_evidence", "duplicate_ids"),
        0,
    )
    diagnostics = []
    data = (None, {}, {})
    try:
        data = _reconcile(root, project, counts, diagnostics)
    except _DuplicateKey:
        counts["duplicate_ids"] += 1
        diagnostics.append({"code": "duplicate_registry_field"})
    except PermissionError:
        diagnostics.append({"code": "unsafe_evidence_path"})
    except READ_ERRORS:
        diagnostics.append({"code": "invalid_project_evidence"})
    return {"safe": not diagnostics, "counts": counts, "diagnostics": diagnostics}, data


def validate(root: Path, project: str) -> dict:
    """Gate activation against current evidence and the lifecycle ledger without writes."""
    report, _ = _run_reconciliation(Path(root).absolute(), project)
    return report


def _check_provenance(hit, key, episode, version, available, parents, route):
    expected = {"episode:" + key, "session:" + episode["session_id"], *episode["atoms"]}
    declared = set(hit.provenance)
    if not expected <= declared or len(declared) != len(hit.provenance):
        return False
    extras = declared - expected
    if route == "legacy":
        return extras == {"route:legacy"}
    routes = {ref for ref in extras if ref.startswith("route:")}
    paths = {ref for ref in extras if ref.startswith("path:")}
    if len(extras) != 2 or len(routes) != 1 or len(paths) != 1:
        return False
    nodes = next(iter(paths)).removeprefix("path:").split(" → ")
    if nodes[-1] != "episode:" + key:
        return False
    parent_nodes = {"task:" + task for task in parents[key]}
    if len(nodes) == 2:
        return nodes[0] in parent_nodes
    if len(nodes) != 5:
        return False
    start, kind, end, evidence, _ = nodes
    proof = evidence.removeprefix("evidence:")
    return (
        evidence.startswith("evidence:")
        and proof in available
        and (end == "episode:" + key or end in parent_nodes)
        and any(
            {edge["source"], edge["target"]} == {start, end}
            and edge["type"] == kind
            and edge["metadata"]["status"] == "active"
            and edge["metadata"]["evidence"] == proof
            for edge in version.get("relations", [])
        )
    )


def _check_hits(hits, root, wiki, project, version, available, parents, diagnostics, route):
    ids = []
    for hit in hits:
        public_id = _opaque(hit.hit_id)
        payload = decode_hit_id(hit.hit_id)
        key = payload.get("episode_id")
        episode = version["episodes"].get(key)
        if (
            hit.source_type != "episode"
            or hit.source_path
            or key not in available
            or hit.hit_id != _hit(project, key, version["revision"])
        ):
            diagnostics.append({"code": "unsafe_search_result", "route": route, "id": public_id})
            continue
        titles = {version["tasks"][task]["title"] for task in parents[key]}
        raw = " ".join(str(row["content"] or "") for row in available[key])
        compact = re.sub(r"\s+", " ", raw).strip()
        detail = expand_hit(hit.hit_id, project_root=root, wiki_root=wiki, memory_project=project)
        if (
            detail.metadata["status"] not in AVAILABLE
            or detail.metadata["episode_id"] != key
            or json.loads(detail.content) != available[key]
            or not _check_provenance(hit, key, episode, version, available, parents, route)
            or hit.title not in titles
            or hit.snippet.removeprefix("...").removesuffix("...") not in compact
        ):
            diagnostics.append({"code": "invalid_search_evidence", "route": route, "id": public_id})
            continue
        if public_id in ids:
            diagnostics.append({"code": "duplicate_search_result", "route": route, "id": public_id})
        ids.append(public_id)
    return ids


def _finalization_counts(shadow, version, diagnostics):
    """Compare registered sessions with the copied ledger, never follow its absolute paths."""
    ledger = _local(shadow / "data/index/session_ledger.json")
    records = json.loads(ledger.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields) if ledger.exists() else {}
    records = records.get("session_finalize", {})
    counts = dict.fromkeys(("finalized", "untracked", "incomplete", "missing_recovery"), 0)
    for session in {entry["session_id"] for entry in version["episodes"].values()}:
        if session not in records:
            # Explicitly linked legacy exports may predate the session ledger.
            counts["untracked"] += 1
            continue
        record = records[session]
        if record.get("session_id") != session or record.get("status") != "completed":
            counts["incomplete"] += 1
            diagnostics.append({"code": "incomplete_session", "id": _opaque(session)})
            continue
        counts["finalized"] += 1
        if record.get("artifact_paths", {}).get("recovery_json_path"):
            brief = _local(shadow / "data/exports/recovery" / f"{_id(session)}.json")
            if not brief.is_file() or json.loads(brief.read_text(encoding="utf-8")).get("session_id") != session:
                counts["missing_recovery"] += 1
                diagnostics.append({"code": "missing_recovery", "id": _opaque(session)})
    return counts


def compare(shadow: Path, project: str, queries: list[str]) -> dict:
    """Rebuild the isolated scoped index and compare the two serving routes."""
    from .migration_route import legacy_hits

    shadow = Path(shadow).resolve()
    report, (version, available, parents) = _run_reconciliation(shadow, project)
    report["comparisons"] = comparisons = []
    if not report["safe"]:
        return report
    wiki = shadow / "wiki"
    diagnostics = report["diagnostics"]
    try:
        report["counts"].update(_finalization_counts(shadow, version, diagnostics))
    except READ_ERRORS:
        diagnostics.append({"code": "invalid_finalization_records"})
    if diagnostics:
        report["safe"] = False
        return report
    try:
        _local(wiki)
        index_path = _local(_file(shadow, "index/memory", project))
        _local(shadow / "data/memory/.registry.lock")
        index = memory_index(shadow, project, rebuild=True)
        rebuilt = json.loads(index_path.read_text(encoding="utf-8"))
        expected = {
            _hit(project, key, version["revision"]) for key in version["episodes"]
        }
        indexed = [
            node["metadata"]["hit_id"] for node in rebuilt["graph"]["nodes"] if node["type"] == "episode"
        ]
        report["counts"]["indexed"] = len(indexed)
        if rebuilt != index or set(indexed) != expected or len(indexed) != len(expected):
            diagnostics.append({"code": "index_reconciliation_failed"})
    except READ_ERRORS:
        diagnostics.append({"code": "index_rebuild_failed"})
    if diagnostics:
        report["safe"] = False
        return report
    for number, query in enumerate(queries, 1):
        try:
            unscoped = search_knowledge(query, project_root=shadow, wiki_root=wiki, limit=LIMIT, backend="lexical")
            legacy = legacy_hits(query, shadow, wiki, project, limit=LIMIT)
            scoped = search_knowledge(
                query, project_root=shadow, wiki_root=wiki, limit=LIMIT, backend="lexical", memory_project=project,
            )
            old = _check_hits(legacy, shadow, wiki, project, version, available, parents, diagnostics, "legacy")
            new = _check_hits(scoped, shadow, wiki, project, version, available, parents, diagnostics, "scoped")
            comparisons.append({
                "query_number": number,
                "unscoped_hit_count": len(unscoped),
                "legacy_hit_ids": old,
                "scoped_hit_ids": new,
                "common_hit_count": len(set(old) & set(new)),
            })
        except (sqlite3.Error, *READ_ERRORS):
            diagnostics.append({"code": "search_comparison_failed", "query_number": number})
    report["safe"] = not diagnostics
    return report
