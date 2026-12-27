"""Project-scoped, manually linked episodes. Only the raw export owns the message text."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PureWindowsPath
from typing import Any

from .artifact_archive import ARCHIVE_READ_ERRORS, archive_path_for, artifact_exists, read_resolved_artifact_text
from .derived_indexes import _atomic_write
from .paths import HarnessPaths
from .process_lock import InterProcessFileLock
from .retrieval_atoms import find_atom_rows, verified_atom_key
from .retrieval_ids import decode_hit_id, encode_hit_id
from .retrieval_types import RetrievalHit, RetrievalHitDetail
from .safe_paths import is_safe_project_artifact_path, safe_artifact_stem, safe_child_path
from .session_start import _normalized_parts, _is_same_or_inside
from .topic_map import TOPIC_MAP_SCHEMA_VERSION, TopicMap, TopicMapEdge, TopicMapNode
from .withdrawals import WithdrawnSession, reviewed_evidence

SOURCES = {"codex": "raw/codex", "claude-code": "raw/claude", "hermes": ""}
REF_PREFIX = {"codex": "codex-thread", "claude-code": "claude-session", "hermes": "hermes-session"}
MESSAGE_FIELDS = ("id", "role", "content", "timestamp")
RECOVERY_FIELDS = ("tool_name", "is_error", "phase")
Json = dict[str, Any]


def _id(value: str) -> str:
    if not isinstance(value, str) or value != value.strip():
        raise ValueError("expected an explicit, stable identifier")
    return safe_artifact_stem(value)


def _instant(value: str) -> datetime:
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("include timezone in --as-of")
    return when.astimezone(timezone.utc)


def _parts(value: str) -> tuple[str, ...]:
    if not isinstance(value, str) or not (Path(value).is_absolute() or PureWindowsPath(value).is_absolute()):
        raise ValueError("workspace paths must be absolute")
    parts = _normalized_parts(value)
    if ".." in parts or len(parts) < 2:
        raise ValueError("unsafe workspace alias")
    return parts


def _file(root: Path, directory: str, project: str) -> Path:
    path = safe_child_path(root / "data" / directory, _id(project), ".json")
    if not is_safe_project_artifact_path(path, root, "data", directory) or path.is_symlink():
        raise PermissionError("unsafe memory path")
    return path


def _history(root: Path, project: str) -> list[Json]:
    path = _file(root, "memory", project)
    if not path.exists():
        return []
    document = json.loads(path.read_text(encoding="utf-8"))
    if document["project_id"] != project or document["schema_version"] != 1:
        raise ValueError("wrong project or unsupported memory schema")
    return document["versions"]


def _session_rows(
    root: Path, episode: Json, aliases: list[str], *, directories: dict[str, Path] | None = None,
    workspace_parts: Callable[[str], tuple[str, ...]] = _parts,
) -> tuple[str, list[Json]]:
    source = episode["source"]
    if source not in SOURCES:
        raise ValueError("unsupported source")
    # The approved export directory is stable within one lookup. Resolve
    # every individual file and open only the form that passed the check.
    directory = directories.get(source) if directories is not None else None
    if directory is None:
        directory = (root / "data/exports" / SOURCES[source]).resolve()
        if not is_safe_project_artifact_path(directory, root, "data", "exports"):
            raise PermissionError("unsafe export directory")
        if directories is not None:
            directories[source] = directory
    path = directory / (_id(episode["session_id"]) + ".json")
    actual = path if path.is_file() else archive_path_for(path)
    resolved = actual.resolve()
    if resolved.parent != directory or resolved.name != actual.name:
        raise PermissionError("unsafe export")
    if not resolved.is_file():
        return "missing", []
    raw = json.loads(read_resolved_artifact_text(resolved))
    header = raw["session"]
    # Hermes stores the channel (e.g. telegram) as the session source.
    adapter = header["source"] if header["source"] in {"codex", "claude-code"} else "hermes"
    if header["id"] != episode["session_id"] or adapter != source:
        return "restricted", []
    if not header.get("cwd") and source != "hermes":
        return "restricted", []
    if header.get("cwd"):
        cwd = workspace_parts(header["cwd"])
        if not any(_is_same_or_inside(cwd, workspace_parts(alias)) for alias in aliases):
            return "restricted", []
    messages = raw["messages"]
    ids = [m["id"] for m in messages]
    if any(type(mid) is not int for mid in ids) or len(ids) != len(set(ids)):
        return "ambiguous", []
    return ("archived" if actual != path else "ok"), messages


def _range(
    root: Path,
    episode: Json,
    aliases: list[str],
    *,
    recovery_fields: bool = False,
    withdrawal: WithdrawnSession | None = None,
    directories: dict[str, Path] | None = None,
    workspace_parts: Callable[[str], tuple[str, ...]] = _parts,
) -> tuple[str, list[Json]]:
    status, messages = _session_rows(root, episode, aliases, directories=directories, workspace_parts=workspace_parts)
    if not messages:
        return status, []
    ids = [m["id"] for m in messages]
    if episode["start"] not in ids or episode["end"] not in ids:
        return "missing", []
    rows = messages[ids.index(episode["start"]) : ids.index(episode["end"]) + 1]
    if not rows:
        return "missing", []
    if withdrawal:
        hidden = withdrawal.hidden_ids((row["id"], str(row.get("content") or "")) for row in messages)
        if any(row["id"] in hidden for row in rows):
            return "withdrawn", []
    fields = (*MESSAGE_FIELDS, *RECOVERY_FIELDS) if recovery_fields else MESSAGE_FIELDS
    selected = [{k: row.get(k) for k in fields} for row in rows]
    return status, selected


def _fingerprint(episode: Json, rows: list[Json]) -> str:
    # Recovery metadata is optional and outside the original sealed schema.
    data = [episode["source"], episode["session_id"], [{k: row[k] for k in MESSAGE_FIELDS} for row in rows]]
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _atom_key(root: Path, ref: str, episode: Json, rows: list[Json], *, catalog=None) -> str:
    kind, atom_id = ref.split(":", 1)
    matches = find_atom_rows(root, kind, [atom_id]) if catalog is None else catalog.get(ref, [])
    if len(matches) != 1:
        raise ValueError("missing or ambiguous atom")
    atom = matches[0]
    session = episode["session_id"]
    expected = f"{REF_PREFIX[episode['source']]}:{session}"
    raw_refs = [value for value in atom.get("source_refs", []) if value.partition(":")[0] in REF_PREFIX.values()]
    for value in raw_refs:
        origin = value.partition("#")[0]
        if origin == expected:
            continue
        # Historical summaries used the Hermes prefix whenever provenance was unknown.
        # Only a manually selected, uniquely backed export can disambiguate that prefix.
        exports = root / "data/exports"
        if origin != f"hermes-session:{session}" or any(
            artifact_exists(exports / directory / f"{session}.json")
            for adapter, directory in SOURCES.items()
            if adapter != episode["source"]
        ):
            raise ValueError("atom belongs to a different session or adapter")
    evidence = set(atom.get("evidence_message_ids") or [])
    if not evidence and raw_refs:
        # Older exports cite a whole micro. Require the full cited range, never guess a narrower span.
        evidence = {int(mid) for value in raw_refs for mid in value.partition("#messages=")[2].split(",") if mid}
    if (
        (atom.get("session_id") or (session if raw_refs else None)) != session
        or not evidence
        or not evidence.issubset({m["id"] for m in rows})
    ):
        raise ValueError("atom must have matching session and message evidence")
    key = verified_atom_key(kind, atom)
    if not key:
        raise ValueError("atom statement missing or inconsistent with content key")
    return key


def _entries(items: list[Json]) -> dict[str, Json]:
    entries = {_id(item["id"]): item for item in items}
    if not entries or len(items) != len(entries):
        raise ValueError("provide nonempty lists with unique IDs")
    return entries


def _seal(root: Path, spec: Json, history: list[Json]) -> Json:
    aliases = spec["aliases"]
    if not isinstance(aliases, list) or not aliases:
        raise ValueError("provide at least one workspace alias")
    roots = [_parts(alias) for alias in aliases]
    episodes = _entries(spec["episodes"])
    tasks = _entries(spec["tasks"])
    linked = set()
    for task_id, task in tasks.items():
        refs = task["episodes"]
        if not isinstance(refs, list) or not refs or not set(refs) <= episodes.keys():
            raise ValueError("unknown or empty episode link")
        linked.update(refs)
        tasks[task_id] = {
            "title": str(task["title"]),
            "topic": _id(task["topic"]) if task.get("topic") else None,
            "episodes": sorted(set(refs)),
        }
    if linked != episodes.keys():
        raise ValueError("every episode must have a task")

    sessions = {(e["source"], e["session_id"]) for e in episodes.values()}
    for path in (root / "data/memory").glob("*.json"):
        if path.stem == spec["project_id"]:
            continue
        for version in _history(root, path.stem):
            for alias in version["aliases"]:
                other = _parts(alias)
                if any(_is_same_or_inside(r, other) or _is_same_or_inside(other, r) for r in roots):
                    raise ValueError("workspace alias already owned by another project")
            if any((e["source"], e["session_id"]) in sessions for e in version["episodes"].values()):
                raise ValueError("session already owned by another project")

    previous = {key: e for v in history for key, e in v["episodes"].items()}
    for key, item in episodes.items():
        episode = {field: item[field] for field in ("source", "session_id", "start", "end")}
        status, rows = _range(root, episode, aliases)
        if not rows:
            raise ValueError(f"{key}: cannot bind source ({status})")
        episode["fingerprint"] = _fingerprint(episode, rows)
        episode["atoms"] = {ref: _atom_key(root, ref, episode, rows) for ref in item.get("atoms", [])}
        if key in previous and previous[key]["fingerprint"] != episode["fingerprint"]:
            raise ValueError("episode identity changed; assign a new ID with replaces")
        replaces = item.get("replaces")
        if replaces:
            if replaces not in previous or replaces in episodes:
                raise ValueError("replaces must name an earlier, retired episode")
            episode["replaces"] = replaces
        episodes[key] = episode
    sealed = {"aliases": sorted(set(aliases)), "tasks": tasks, "episodes": episodes}
    sealed["relations"] = _relations(spec.get("relations", []), tasks, episodes)
    return sealed


def _relations(items, tasks, episodes):
    """Only explicit, locally bound evidence may enable traversal."""
    edges = {}
    for item in items:
        kind, source, target = item["type"], item["source"], item["target"]
        if kind not in {"continues", "depends_on", "resolved_by"}:
            raise ValueError("unsupported task relation")
        targets = episodes if kind == "resolved_by" else tasks
        if source not in tasks or target not in targets or (targets is tasks and source == target):
            raise ValueError("invalid or non-local relation endpoint")
        basis = item.get("basis", "evidence")
        status = item.get("status", "active" if basis == "evidence" else "proposed")
        if basis not in {"evidence", "inferred"} or status not in {"active", "proposed", "historical"}:
            raise ValueError("invalid relation basis or status")
        evidence = item.get("evidence", target if kind == "resolved_by" else None)
        if evidence is not None and evidence not in episodes:
            raise ValueError("unknown relation evidence")
        approved = item.get("approved") is True
        if status == "active" and (not evidence or (basis == "inferred" and not approved)):
            raise ValueError("active relation needs evidence and inferred links need explicit approval")
        src = "task:" + source
        dst = ("episode:" if kind == "resolved_by" else "task:") + target
        if (src, dst, kind) in edges:
            raise ValueError("duplicate task relation")
        edges[src, dst, kind] = TopicMapEdge(
            src,
            dst,
            kind,
            {
                "basis": basis,
                "status": status,
                "approved": approved,
                "evidence": evidence,
            },
        ).to_dict()
    return [edges[k] for k in sorted(edges)]


def _write(path: Path, data: Json) -> None:
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


def _auto_ranges(root: Path, spec: Json) -> Json:
    """Expand only explicitly assigned sessions. Never infer a project from a matching title."""
    from .episode_recovery import build_episodes

    groups = {}
    expanded = []
    for item in spec["episodes"]:
        if not item.get("auto"):
            expanded.append(item)
            continue
        alias = _id(item["id"])
        if alias in groups:
            raise ValueError("duplicate automatic group")
        status, messages = _session_rows(root, item, spec["aliases"])
        if not messages:
            raise ValueError(f"cannot segment source ({status})")
        raw = {"session": {"id": item["session_id"], "source": item["source"]}, "messages": messages}
        projection = build_episodes(HarnessPaths(project_root=root), raw)
        groups[alias] = []
        remaining = set(item.get("atoms", []))
        for e in projection["episodes"]:
            if e["superseded"] or e.get("withdrawn"):
                continue
            child = {k: e[k] for k in ("source", "session_id", "start", "end")}
            child["id"] = e["id"] + "-" + e["input_hash"][:12]
            child["atoms"] = []
            if remaining:
                _, rows = _range(root, child, spec["aliases"])
                for ref in sorted(remaining):
                    try:
                        _atom_key(root, ref, child, rows)
                    except ValueError:
                        continue
                    child["atoms"].append(ref)
                    remaining.remove(ref)
            expanded.append(child)
            groups[alias].append(child["id"])
        if remaining or not groups[alias]:
            raise ValueError(f"{alias}: no unambiguous active segment for requested evidence")

    def single(key):
        if key not in groups:
            return key
        if len(groups[key]) != 1:
            raise ValueError("ambiguous automatic relation endpoint; select a specific segment")
        return groups[key][0]

    tasks = [
        dict(task, episodes=[key for name in task["episodes"] for key in groups.get(name, [name])])
        for task in spec["tasks"]
    ]
    relations = []
    for relation in spec.get("relations", []):
        edge = dict(relation)
        if "evidence" in edge:
            edge["evidence"] = single(edge["evidence"])
        if edge["type"] == "resolved_by":
            edge["target"] = single(edge["target"])
        relations.append(edge)
    return dict(spec, episodes=expanded, tasks=tasks, relations=relations)


def import_memory(root: Path, spec: Json, *, now: datetime | None = None) -> Json:
    project = _id(spec["project_id"])
    file = _file(root, "memory", project)
    with InterProcessFileLock(file.parent / ".registry.lock"):
        history = _history(root, project)
        if any(item.get("auto") for item in spec["episodes"]):
            spec = _auto_ranges(root, spec)
        sealed = _seal(root, spec, history)
        if not history or any(history[-1].get(k, []) != v for k, v in sealed.items()):
            if spec.get("base_revision", 0) != len(history):
                raise ValueError("stale base_revision")
            stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            if history and stamp <= _instant(history[-1]["recorded_at"]):
                raise ValueError("non-monotonic revision time")
            history.append(dict(sealed, revision=len(history) + 1, recorded_at=stamp.isoformat()))
            _write(file, {"schema_version": 1, "project_id": project, "versions": history})
        return _build_index(root, project, rebuild=True)


def _version(root: Path, project: str, revision: int | None, as_of: str | None) -> Json | None:
    cutoff = _instant(as_of) if as_of else None
    return next(
        (
            v
            for v in reversed(_history(root, project))
            if (revision is None or v["revision"] == revision) and (not cutoff or _instant(v["recorded_at"]) <= cutoff)
        ),
        None,
    )


def _reverse(version: Json) -> dict[str, list[str]]:
    reverse = defaultdict(list)
    for task, data in version["tasks"].items():
        for key in data["episodes"]:
            reverse["episode:" + key].append(task)
    for key, episode in version["episodes"].items():
        reverse[f"session:{episode['source']}:{episode['session_id']}"].append(key)
        for ref in episode["atoms"]:
            reverse[ref].append(key)
        if episode.get("replaces"):
            reverse["replaces:" + episode["replaces"]].append(key)
    for relation in version.get("relations", []):
        reverse["incoming:" + relation["target"]].append(relation["source"])
    return {key: sorted(values) for key, values in reverse.items()}


def _hit(project: str, key: str, revision: int | None = None) -> str:
    return encode_hit_id({"source_type": "episode", "project_id": project, "episode_id": key, "revision": revision})


def _task_title(version: Json, key: str, withdrawals: dict[str, WithdrawnSession]) -> str:
    task = version["tasks"][key]
    title = task["title"]
    for episode_id in task["episodes"]:
        source = withdrawals.get(version["episodes"][episode_id]["session_id"])
        if source and source.matches_text(title):
            return key
    return title


def memory_index(root: Path, project: str, *, rebuild: bool = False, as_of: str | None = None) -> Json:
    """Build a scoped TopicMap view, kept separate from the unscoped search graph."""
    if rebuild:
        with InterProcessFileLock(_file(root, "memory", project).parent / ".registry.lock"):
            return _build_index(root, project, rebuild=True, as_of=as_of)
    return _build_index(root, project, rebuild=False, as_of=as_of)


def _build_index(root: Path, project: str, *, rebuild: bool, as_of: str | None = None) -> Json:
    version = _version(root, project, None, as_of)
    if version is None:
        raise ValueError("no project revision at this time")
    reverse = _reverse(version)
    paths = HarnessPaths(project_root=root)
    withdrawals, inactive = reviewed_evidence(paths, as_of=as_of)
    historical = set()
    for key, episode in version["episodes"].items():
        if inactive.intersection(episode["atoms"]):
            historical.add(key)
            continue
        withdrawal = withdrawals.get(episode["session_id"])
        if withdrawal is None:
            continue
        try:
            _, rows = _range(root, episode, version["aliases"], withdrawal=withdrawal)
            if not rows or _fingerprint(episode, rows) != episode["fingerprint"]:
                historical.add(key)
        except (ValueError, KeyError, TypeError, *ARCHIVE_READ_ERRORS):
            historical.add(key)
    nodes, edges = {}, []

    def node(key, title, **metadata):
        nodes[key] = TopicMapNode(key, key.split(":")[0], title, "", metadata)

    def edge(a, b, relation, status="active"):
        edges.append(TopicMapEdge(a, b, relation, {"basis": "evidence", "status": status}))

    parent = "project:" + project
    node(parent, project)
    for task, data in version["tasks"].items():
        topic = data["topic"]
        if topic and "topic:" + topic not in nodes:
            node("topic:" + topic, topic)
            edge(parent, "topic:" + topic, "contains_topic")
        node("task:" + task, _task_title(version, task, withdrawals))
        edge("topic:" + topic if topic else parent, "task:" + task, "contains_task")
        for key in data["episodes"]:
            edge("task:" + task, "episode:" + key, "references", "historical" if key in historical else "active")
    for key, episode in version["episodes"].items():
        status = "historical" if key in historical else "active"
        session = f"session:{episode['source']}:{episode['session_id']}"
        node(session, episode["session_id"])
        node("episode:" + key, key, hit_id=_hit(project, key, version["revision"]), **episode)
        edge(session, "episode:" + key, "contains_episode", status)
        for ref in episode["atoms"]:
            node(ref, ref)
            edge(ref, "episode:" + key, "supported_by", status)
    for relation in version.get("relations", []):
        meta = dict(relation["metadata"])
        target = relation["target"]
        if meta["evidence"] in historical or (target.startswith("episode:") and target[8:] in historical):
            meta["status"] = "historical"
        edges.append(TopicMapEdge(relation["source"], relation["target"], relation["type"], meta))
    graph = TopicMap(TOPIC_MAP_SCHEMA_VERSION, list(nodes.values()), edges)
    result = {
        "project_id": project,
        "revision": version["revision"],
        "recorded_at": version["recorded_at"],
        "reverse": reverse,
        "graph": graph.to_dict(),
    }
    if rebuild:
        if as_of:
            raise ValueError("cannot overwrite the current index with a historical view")
        _write(_file(root, "index/memory", project), result)
    return result


def expand_memory(
    root: Path,
    project: str,
    hit_id: str,
    *,
    as_of: str | None = None,
    revision: int | None = None,
    recovery_fields: bool = False,
) -> RetrievalHitDetail:
    """Resolve exclusively through this project's sealed records. Never trust paths in a hit."""
    version = _version(root, project, revision, as_of)
    metadata = {"project_id": project, "revision": version["revision"] if version else None, "as_of": as_of}

    def result(status, rows=None, **extra):
        content = json.dumps(rows, ensure_ascii=False, indent=2) if rows else ""
        hit = RetrievalHit(
            hit_id,
            "episode",
            "",
            extra.get("episode_id", project),
            "",
            1.0 if rows else 0.0,
            extra.get("provenance", []),
        )
        return RetrievalHitDetail(hit, content, dict(metadata, status=status, **extra))

    if version is None:
        return result("missing")
    episodes = version["episodes"]
    reverse = _reverse(version)
    key = None
    refs = []
    expected_key = None
    if hit_id.startswith("episode:"):
        key = hit_id.removeprefix("episode:")
    elif hit_id in reverse and hit_id.partition(":")[0] in {"claim", "decision", "question", "entity", "concept"}:
        refs = [hit_id]
    else:
        try:
            payload = decode_hit_id(hit_id)
        except ValueError:
            payload = {}
        if payload.get("source_type") == "episode":
            if payload.get("project_id") != project:
                return result("restricted")
            key = _id(payload.get("episode_id"))
            if payload.get("revision") is not None and type(payload["revision"]) is not int:
                raise ValueError("invalid project revision")
            if payload.get("revision") and payload["revision"] > version["revision"]:
                return result("missing")
        elif payload.get("source_type") == "atom":
            if not isinstance(payload.get("atom_ids"), list):
                raise ValueError("invalid atom hit")
            refs = [f"{payload.get('atom_kind')}:{atom_id}" for atom_id in payload["atom_ids"]]
            expected_key = payload.get("content_key")
        elif payload.get("source_type") == "topic_map_node":
            refs = [str(payload.get("node_id", ""))]
        else:
            refs = [ref for e in episodes.values() for ref in e["atoms"] if ref.partition(":")[2] == hit_id]
    if key is None:
        matches = sorted(
            {
                k
                for ref in refs
                for k in reverse.get(ref, [])
                if k in episodes
                and ref in episodes[k]["atoms"]
                and (not expected_key or episodes[k]["atoms"][ref] == expected_key)
            }
        )
        if len(matches) != 1:
            return result("ambiguous" if matches else "missing", candidates=matches)
        key = matches[0]
    if key not in episodes:
        replacements = reverse.get("replaces:" + key, [])
        if replacements:
            return result("ambiguous" if len(replacements) > 1 else "replaced", candidates=replacements)
        return result("missing")
    episode = episodes[key]
    details = {
        "episode_id": key,
        "tasks": reverse["episode:" + key],
        "source": episode["source"],
        "session_id": episode["session_id"],
        "message_range": [episode["start"], episode["end"]],
        "fingerprint": episode["fingerprint"],
        "provenance": sorted(episode["atoms"]),
    }
    try:
        paths = HarnessPaths(project_root=root)
        withdrawals, inactive = reviewed_evidence(paths, as_of=as_of)
        if inactive.intersection(episode["atoms"]):
            return result("withdrawn", **details)
        withdrawal = withdrawals.get(episode["session_id"])
        status, rows = _range(
            root, episode, version["aliases"], recovery_fields=recovery_fields, withdrawal=withdrawal
        )
        if not rows:
            return result(status, **details)
        if _fingerprint(episode, rows) != episode["fingerprint"]:
            return result("changed", **details)
        for ref, stored in episode["atoms"].items():
            if _atom_key(root, ref, episode, rows) != stored:
                return result("changed", **details)
        return result(status, rows, **details)
    except PermissionError:
        return result("restricted", **details)
    except (ValueError, KeyError, TypeError, *ARCHIVE_READ_ERRORS):
        return result("unavailable", **details)
