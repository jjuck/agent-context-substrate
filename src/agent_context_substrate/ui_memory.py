"""Read-only task and evidence queries over the scoped memory registry."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from .artifact_archive import archive_path_for
from .episode_recovery import _extract, _verification
from .memory_pointers import SOURCES, _history, _id, _version, expand_memory, memory_index
from .retrieval_atoms import ATOM_SOURCE_PATHS
from .ui_safe import check, mask
from .wiki_evidence import is_talk

Json = dict[str, Any]


def _registry(root: Path, project: str) -> Path:
    data = check(root / "data", root)
    return check(data / "memory" / f"{_id(project)}.json", data)


def _check_lifecycle(data: Path) -> None:
    for file in ("lifecycle.jsonl", "claims.jsonl", "decisions.jsonl"):
        check(data / "atoms" / file, data)


def _check_episode(root: Path, episode: Json) -> None:
    data = root / "data"
    exports = data / "exports"
    directory = exports / SOURCES[episode["source"]]
    plain = directory / f"{_id(episode['session_id'])}.json"
    check(plain, data)
    check(archive_path_for(plain), data)
    for ref in episode["atoms"]:
        check(root / ATOM_SOURCE_PATHS[ref.partition(":")[0]], data)


def _instant(timestamp: object) -> str | None:
    try:
        if type(timestamp) in (int, float):
            return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()
        if isinstance(timestamp, str):
            parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _episode_state(root: Path, project: str, event: str, episode: Json, revision: int) -> Json:
    try:
        _check_episode(root, episode)
    except PermissionError:
        return {"state": "unknown", "time": None, "verified": None, "reason": "Source restricted"}
    detail = expand_memory(root, project, f"episode:{event}", revision=revision, recovery_fields=True)
    if not detail.content:
        return {
            "state": "unknown",
            "time": None,
            "verified": None,
            "reason": f"Source {detail.metadata['status']}",
        }

    # Derive state from the scoped rows with the same rules as episode recovery.
    # Only return state and timestamps here. Source rows are exposed by evidence().
    source_rows = json.loads(detail.content)
    rows = []
    for row in source_rows:
        role = row["role"]
        text = str(row["content"] or "").strip()
        if text and (role == "tool" or (role in ("user", "assistant") and is_talk(role, text))):
            rows.append(dict(row, content=text))
    summary = _extract(rows, [])
    passed = [row for row in rows if _verification(row) == "passed"]
    time = max(filter(None, (_instant(row["timestamp"]) for row in source_rows)), default=None)
    verified = max(filter(None, (_instant(row["timestamp"]) for row in passed)), default=None)
    return {
        "state": summary["state"],
        "time": time,
        "verified": verified,
        "reason": "Passing check in scoped evidence" if passed else "Linked in project registry",
    }


def _episode_history(versions: list[Json]) -> dict[str, list[str]]:
    changes = defaultdict(list)
    previous = {}
    for version in versions:
        date = _instant(version["recorded_at"])
        for key, episode in version["episodes"].items():
            if previous.get(key) != episode:
                changes[key].append(f"Revision {version['revision']}" + (f" · {date}" if date else ""))
                if episode.get("replaces"):
                    changes[key].append(f"Replaces {mask(episode['replaces'])}")
        previous = version["episodes"]
    return changes


def _relation_labels(edges: list[Json], labels: dict[str, str]) -> dict[str, list[str]]:
    links = defaultdict(list)
    for edge in edges:
        if edge["type"] not in {"continues", "depends_on", "resolved_by"}:
            continue
        source, target = edge["source"], edge["target"]
        if source not in labels or target not in labels:
            continue
        kind = edge["type"].replace("_", " ")
        status = edge["metadata"]["status"]
        text = f"{labels[source]} → {kind} → {labels[target]} ({status})"
        links[source].append(text)
        links[target].append(text)
    return links


def memory(root: Path, project: str, query: str = "") -> Json:
    """Return display metadata and derived state without including any source excerpts."""
    root = root.resolve()
    if not _registry(root, project).is_file():
        return {"tasks": [], "events": [], "verified": None}
    _check_lifecycle(root / "data")
    index = memory_index(root, project)
    revision = index["revision"]
    versions = [version for version in _history(root, project) if version["revision"] <= revision]
    history = _episode_history(versions)
    nodes, edges = (index["graph"][field] for field in ("nodes", "edges"))
    labels = {node["node_id"]: mask(node["label"]) for node in nodes}
    parents = {
        edge["target"]: labels[edge["source"]] if edge["source"].startswith("topic:") else None
        for edge in edges
        if edge["type"] == "contains_task"
    }
    links = _relation_labels(edges, labels)
    terms = query.casefold().split()
    events, states, verified = [], {}, None
    for node in nodes:
        if node["type"] != "episode":
            continue
        key = node["node_id"]
        event = key.removeprefix("episode:")
        tasks = index["reverse"][key]
        task_keys = [f"task:{task}" for task in tasks]
        detail = _episode_state(root, project, event, node["metadata"], revision)
        verified = max(filter(None, (verified, detail["verified"])), default=None)
        for task in tasks:
            # The latest timed episode determines current task state. Unknown state
            # does not overwrite evidence that has a known state.
            state = (detail["time"] or "", event, detail["state"])
            if state[2] != "unknown" and (task not in states or state > states[task]):
                states[task] = state

        relations = sorted({link for endpoint in [key, *task_keys] for link in links[endpoint]})
        fields = {
            "task": " ".join(labels[task_key] for task_key in task_keys),
            "topic": " ".join(parents[task_key] or "" for task_key in task_keys),
            "evidence ID": " ".join([labels[key], *(mask(ref) for ref in node["metadata"]["atoms"])]),
            "relation": " ".join(relations),
        }
        searchable = " ".join(fields.values()).casefold()
        if not all(term in searchable for term in terms):
            continue
        matches = [name for name, value in fields.items() if any(term in value.casefold() for term in terms)]
        events.append(
            {
                "id": event,
                "title": labels[key],
                "time": detail["time"],
                "task": tasks[0],
                "tasks": tasks,
                "relations": relations,
                "history": history[event],
                "reason": (f"Matched {', '.join(matches)}. " if matches else "") + detail["reason"],
            }
        )
    tasks = [
        {"id": key[5:], "title": labels[key], "parent": parent, "status": states.get(key[5:], ("", "", "unknown"))[2]}
        for key, parent in sorted(parents.items())
    ]
    events.sort(key=lambda event: (event["time"] or "", event["id"]), reverse=True)
    return {"tasks": tasks, "events": events, "verified": verified}


def evidence(root: Path, project: str, event_id: str) -> str:
    """Open just the requested project's current episode, masking each message."""
    root = root.resolve()
    _registry(root, project)
    event_id = _id(event_id)
    version = _version(root, project, None, None)
    if not version or event_id not in version["episodes"]:
        raise FileNotFoundError("Episode not found in this project")
    _check_lifecycle(root / "data")
    _check_episode(root, version["episodes"][event_id])
    detail = expand_memory(root, project, f"episode:{event_id}", revision=version["revision"])
    if not detail.content:
        status = detail.metadata["status"]
        if status == "restricted":
            raise PermissionError("Episode evidence is outside the project scope")
        if status == "missing":
            raise FileNotFoundError("Episode evidence is missing")
        raise ValueError(f"Episode evidence is {status}")
    rows = json.loads(detail.content)
    for row in rows:
        for key, value in row.items():
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            if isinstance(value, str):
                row[key] = mask(value)
    return json.dumps(rows, ensure_ascii=False, indent=2)
