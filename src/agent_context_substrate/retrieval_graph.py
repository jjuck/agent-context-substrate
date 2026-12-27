from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .atom_lifecycle import approved_event_ids, compute_atom_state, inactive_atom_refs, lifecycle_ledger_path
from .atoms import atom_content_key, normalize_atom_text
from .paths import HarnessPaths
from .retrieval_atoms import ATOM_SOURCE_PATHS, atom_row_text, load_atom_rows, verified_atom_key
from .retrieval_ids import decode_hit_id, encode_hit_id
from .retrieval_packets import packet_is_current
from .retrieval_proposals import ProposalVisibility, RETIRED_PROMOTION_STATUSES
from .retrieval_scoring import make_snippet, score_text
from .retrieval_sources import iter_jsonl_objects, json_search_text, load_context_packet, load_json_list, load_json_object
from .retrieval_types import RetrievalHit
from .safe_paths import is_safe_project_artifact_path, safe_wiki_target_path
from .wiki_evidence import export_stamp
from .withdrawals import WithdrawnSession, reviewed_evidence


GRAPH_DIRECTIONS = ("both", "out", "in")
DEFAULT_HUB_LIMIT = 50
DEFAULT_GRAPH_BUDGET = 200


def _direct_review_path(path: Path, root: Path) -> bool:
    """Keep validation on the named artifact, including under linked directories."""
    try:
        relative = path.absolute().relative_to(root.absolute())
        return path.resolve() == root.resolve() / relative and not path.is_symlink()
    except (OSError, RuntimeError, ValueError):
        return False


class _GraphVisibility:
    def __init__(
        self, project_root: Path, wiki_root: Path | None, *, as_of: str | None = None,
        atom_sources: dict[str, list[dict] | None] | None = None,
        reviewed: tuple[dict[str, WithdrawnSession], set[str]] | None = None,
    ) -> None:
        self.project_root = project_root
        self.wiki_root = wiki_root
        self.as_of = as_of
        self.proposals = ProposalVisibility(project_root, as_of=as_of)
        self._artifacts: dict[Path, dict[str, list[dict]] | None] = {}
        self._atom_texts: dict[str, dict[str, str] | None] = {}
        self._atom_sources = atom_sources
        self._packet_cache: dict[Path, tuple[str, str] | None] = {}
        self._wiki_cache: dict[Path, str | None] = {}
        self._reviewed = reviewed

    def _stale_atom(self, node: dict) -> bool:
        kind, _, atom_id = str(node.get("node_id", "")).partition(":")
        if not (source := ATOM_SOURCE_PATHS.get(kind)) or node.get("source_path") != source:
            return False
        if kind not in self._atom_texts:
            rows = load_atom_rows(self.project_root, kind) if self._atom_sources is None else self._atom_sources[kind]
            self._atom_texts[kind] = None if rows is None else {
                str(row["atom_id"]): atom_row_text(kind, row)
                for row in rows if row.get("atom_id") and verified_atom_key(kind, row)
            }
        texts = self._atom_texts[kind]
        if texts is None:
            return False
        if node.get("type") != kind or atom_id not in texts:
            return True
        # Compare the actual statements. A saved key may belong to a replaced
        # row. Equal strings need neither normalization nor two new digests.
        text, label = texts[atom_id], str(node.get("label", ""))
        return text != label and normalize_atom_text(text) != normalize_atom_text(label)

    def _load(self, path: Path, kind: str) -> dict[str, list[dict]] | None:
        records: dict[str, list[dict]] = defaultdict(list)
        if kind == "promotion":
            candidates = load_json_list(path)
            if candidates is None:
                return None
            for candidate in candidates:
                if isinstance(candidate, dict) and candidate.get("candidate_id"):
                    records[str(candidate["candidate_id"])].append(candidate)
        elif kind == "wiki_patch":
            proposal = load_json_object(path)
            if proposal is None:
                return None
            operations = proposal.get("operations")
            for operation in operations if isinstance(operations, list) else []:
                if isinstance(operation, dict) and operation.get("patch_id"):
                    records[str(operation["patch_id"])].append({**operation, "packet_id": proposal.get("packet_id", "")})
        elif path.is_file():
            try:
                for index, (_, record) in enumerate(iter_jsonl_objects(path)):
                    records[str(record.get("patch_id") or index)].append(record)
            except (OSError, UnicodeError):
                return None
        else:
            return None
        return records

    def _is_retired(self, node: dict) -> bool:
        kind, _, record_id = str(node.get("node_id", "")).partition(":")
        if kind not in {"promotion", "wiki_patch", "applied_patch"}:
            return False
        relative = Path(str(node.get("source_path") or ""))
        directory = "promotions" if kind == "promotion" else "wiki_patches"
        filename_ok = relative.name == "applied.jsonl" if kind == "applied_patch" else relative.suffix == ".json"
        path = self.project_root / relative
        metadata = node.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        if relative.parent.parts == ("data", directory) and filename_ok:
            if path not in self._artifacts:
                self._artifacts[path] = self._load(path, kind) if is_safe_project_artifact_path(
                    path, self.project_root, "data", directory,
                ) else None
            if (records := self._artifacts[path]) is not None:
                matches = records.get(record_id, [])
                if kind == "promotion":
                    if "target_page" in metadata:
                        matches = [record for record in matches if str(record.get("target_page", "")) == metadata["target_page"]]
                    return not matches or any(not self.proposals.candidate_is_current(record) for record in matches)
                if kind == "applied_patch":
                    # Repeated patch IDs share a node bearing the first journal row's metadata.
                    matches = [row for row in matches if all(
                        key not in metadata or str(row.get(key, "")) == metadata[key] for key in ("created_at", "target")
                    )]
                return not matches or any(
                    not self.proposals.patch_is_current(
                        record, str(record.get("packet_id") or ""), applied=kind == "applied_patch",
                    ) for record in matches
                )
        return kind == "promotion" and str(metadata.get("status", "")) in RETIRED_PROMOTION_STATUSES

    def _stale_aggregates(self, nodes: list[dict]) -> set[str]:
        paths = HarnessPaths(project_root=self.project_root)
        if not lifecycle_ledger_path(paths).is_file():
            return set()
        if self._reviewed is None:
            self._reviewed = reviewed_evidence(paths, as_of=self.as_of, sources=self._atom_sources)
        retired, inactive = self._reviewed
        if not retired and not inactive:
            return set()

        packet_nodes = []
        wiki_nodes = []
        for node in nodes:
            node_id = str(node.get("node_id", ""))
            kind, _, key = node_id.partition(":")
            source = str(node.get("source_path") or "")
            if kind == "packet" and retired and source:
                path = self.project_root / source
                packet_nodes.append((node, key, path))
            elif kind == "wiki_page" and self.wiki_root is not None:
                candidate = self.wiki_root / key
                path = None
                try:
                    if (_direct_review_path(candidate, self.wiki_root)
                            and safe_wiki_target_path(wiki_root=self.wiki_root, target=key) is not None):
                        path = candidate
                except (OSError, RuntimeError, ValueError):
                    pass
                wiki_nodes.append((node, path))

        from .wiki_review import correction_impacts

        unread = {path for _, path in wiki_nodes if path is not None} - self._wiki_cache.keys()
        if unread:
            wiki_paths = HarnessPaths(project_root=self.project_root, wiki_root=self.wiki_root)
            candidates = {}
            for path in unread:
                self._wiki_cache[path] = None
                try:
                    if (_direct_review_path(path, wiki_paths.wiki_root)
                            and (stamp := export_stamp(path)) is not None and path.is_file()):
                        with path.open(encoding="utf-8") as page:
                            self._wiki_cache[path] = next(
                                (line[2:].strip() or path.stem for line in page if line.startswith("# ")), path.stem,
                            )
                        candidates[path.resolve()] = (path, stamp)
                except (OSError, RuntimeError, ValueError):
                    self._wiki_cache[path] = None
            if candidates:
                try:
                    stale = {Path(item["page"]) for item in correction_impacts(
                        wiki_paths, pages=[path for path, _ in candidates.values()],
                        allow_path=_direct_review_path, as_of=self.as_of,
                    )}
                except (OSError, RuntimeError, ValueError):
                    # A concurrently changed page is not verifiable in this search.
                    stale = candidates.keys()
                for canonical, (path, stamp) in candidates.items():
                    if (canonical in stale or not _direct_review_path(path, wiki_paths.wiki_root)
                            or export_stamp(path) != stamp):
                        self._wiki_cache[path] = None

        hidden = {
            node["node_id"] for node, path in wiki_nodes
            if path is None or self._wiki_cache.get(path) is None
            # Link and patch nodes can use the stable filename instead of an H1.
            or node.get("label") not in {self._wiki_cache[path], Path(str(node["node_id"]).partition(":")[2]).stem}
        }
        for node, key, path in packet_nodes:
            if path not in self._packet_cache:
                packet = load_context_packet(path) if is_safe_project_artifact_path(
                    path, self.project_root, "data", "exports", "context_packets",
                ) else None
                self._packet_cache[path] = (
                    (packet.packet_id, packet.task_title or packet.packet_id)
                    if packet is not None and packet_is_current(packet, retired) else None
                )
            if self._packet_cache[path] != (key, node.get("label") or node["node_id"]):
                hidden.add(node["node_id"])
        return hidden

    def current(
        self, nodes: list[dict], edges: list[dict], *, aggregate_scope: set[str] | None = None,
    ) -> tuple[list[dict], list[dict]]:
        hidden = {str(node["node_id"]) for node in nodes if self._stale_atom(node) or self._is_retired(node)}
        hidden.update(self._stale_aggregates(
            nodes if aggregate_scope is None else [node for node in nodes if str(node.get("node_id")) in aggregate_scope],
        ))
        targets_by_patch: dict[str, str] = {}
        current_targets: dict[str, set[str]] = {}
        for node in nodes:
            key = str(node.get("node_id", ""))
            metadata = node.get("metadata")
            if key.startswith("applied_patch:") and isinstance(metadata, dict) and metadata.get("target"):
                targets_by_patch[key] = f"wiki_page:{metadata['target']}"
            elif key.startswith("wiki_patch:"):
                path = self.project_root / str(node.get("source_path") or "")
                rows = (self._artifacts.get(path) or {}).get(key.removeprefix("wiki_patch:"), [])
                targets = {f"wiki_page:{row['target']}" for row in rows if row.get("target")}
                if targets:
                    current_targets[key] = targets

        page_sources: dict[str, set[str]] = defaultdict(set)
        applied_links: dict[tuple[str, str], set[str]] = defaultdict(set)
        retired_targets: set[tuple[str, str]] = set()
        for patch, page in targets_by_patch.items():
            page_sources[page].add(patch)
        for edge in edges:
            source, target = _edge_endpoints(edge)
            if edge.get("type") == "targets" and source.startswith("wiki_patch:"):
                if source in current_targets and target not in current_targets[source]:
                    retired_targets.add((source, target))
                    page_sources.setdefault(target, set())
                else:
                    page_sources[target].add(source)
            if edge.get("type") == "applied_from" and target in targets_by_patch:
                applied_links[(targets_by_patch[target], source)].add(target)
        if not hidden and not retired_targets:
            return nodes, edges

        def edge_is_retired(edge: dict) -> bool:
            source, target = _edge_endpoints(edge)
            if source in hidden or target in hidden:
                return True
            if edge.get("type") == "targets" and (source, target) in retired_targets:
                return True
            metadata = edge.get("metadata")
            if edge.get("type") != "derived_from" or not isinstance(metadata, dict):
                return False
            via = str(metadata.get("via", ""))
            applied = applied_links.get((source, via))
            return via in hidden or bool(applied and applied <= hidden)

        current_edges = [edge for edge in edges if not edge_is_retired(edge)]
        if self.wiki_root is not None:
            linked = {key for edge in current_edges for key in _edge_endpoints(edge)}
            for page, sources in page_sources.items():
                if not page.startswith("wiki_page:") or page in linked or not sources <= hidden:
                    continue
                path = safe_wiki_target_path(wiki_root=self.wiki_root, target=page.removeprefix("wiki_page:"))
                if path is None or not path.is_file():
                    hidden.add(page)
        return [node for node in nodes if str(node.get("node_id", "")) not in hidden], current_edges


def _edge_endpoints(edge: dict) -> tuple[str, str]:
    return str(edge.get("source", "")), str(edge.get("target", ""))


def _graph_atom_key(node: dict) -> str | None:
    kind = str(node.get("type", ""))
    source = node.get("source_path")
    if kind in ATOM_SOURCE_PATHS and source in (ATOM_SOURCE_PATHS[kind], "data/atoms/lifecycle.jsonl"):
        return atom_content_key(kind, str(node.get("label", "")))
    return None


def _graph_atom_keys(node_ids, nodes_by_id: dict) -> dict[str, str]:
    return {
        node_id: key for node_id in node_ids
        if node_id in nodes_by_id and (key := _graph_atom_key(nodes_by_id[node_id])) is not None
    }


def ensure_current_topic_map_hit(
    path: Path, project_root: Path, wiki_root: Path, hit: dict, *, include_history: bool = False,
) -> tuple[dict, dict]:
    """Reconstruct one saved hit from the same graph snapshot used to validate it."""
    if not is_safe_project_artifact_path(path, project_root, "data", "index"):
        raise ValueError("Unsafe project path for topic map hit")
    payload = load_json_object(path)
    if payload is None or not isinstance(payload.get("nodes"), list) or not isinstance(payload.get("edges", []), list):
        raise ValueError("Topic map hit no longer matches the graph. Search again.")
    nodes = [node for node in payload["nodes"] if isinstance(node, dict)]
    edges = [edge for edge in payload.get("edges", []) if isinstance(edge, dict)]
    node_records = defaultdict(list)
    for node in nodes:
        if isinstance(node.get("node_id"), str):
            node_records[node["node_id"]].append(node)
    edge_records = defaultdict(list)
    for edge in edges:
        if all(isinstance(edge.get(field), str) for field in ("source", "target", "type")):
            edge_records[_edge_key(edge)].append(edge)
    source_type = hit.get("source_type")
    edge_keys: list[tuple[str, str, str]] = []
    if source_type == "topic_map_node":
        node_ids = [str(hit.get("node_id", ""))]
    elif source_type == "topic_map_edge":
        source = str(hit.get("edge_source", ""))
        target = str(hit.get("edge_target", ""))
        node_ids = [source, target]
        edge_keys = [(source, target, str(hit.get("edge_type", "")))]
    elif source_type == "topic_map_path":
        node_ids, edge_keys = _saved_graph_path(hit)
    else:
        raise ValueError("Unknown topic map hit type")
    if any(not key or len(node_records[key]) != 1
           or not isinstance(node_records[key][0].get("type"), str) or not node_records[key][0]["type"]
           for key in node_ids):
        raise ValueError("Topic map hit no longer matches a unique node. Search again.")
    if any(not all(key) or len(edge_records[key]) != 1 for key in edge_keys):
        raise ValueError("Topic map hit no longer matches a unique edge. Search again.")
    nodes_by_id = {key: node_records[key][0] for key in node_ids}
    current_keys = _graph_atom_keys(node_ids, nodes_by_id)
    saved_keys = hit.get("atom_keys")
    if isinstance(saved_keys, dict):
        if saved_keys != current_keys:
            raise ValueError("Topic map atom hit no longer matches the graph. Search again.")
    elif current_keys:
        if source_type == "topic_map_node":
            node = nodes_by_id[node_ids[0]]
            if hit.get("title") != (node.get("label") or node_ids[0]):
                raise ValueError("Topic map atom hit no longer matches the graph. Search again.")
        elif _legacy_topic_map_replay_is_ambiguous(project_root, current_keys):
            raise ValueError("Topic map atom hit no longer matches a verified graph snapshot. Search again.")
    if not include_history:
        visible_nodes, visible_edges = _GraphVisibility(project_root, wiki_root).current(
            nodes, edges, aggregate_scope=set(node_ids),
        )
        visible_ids = {str(node.get("node_id", "")) for node in visible_nodes}
        graph_filter = GraphFilter()
        visible_edge_ids = {_edge_key(edge) for edge in visible_edges if graph_filter.allows(edge)}
        if not set(node_ids) <= visible_ids or not set(edge_keys) <= visible_edge_ids:
            raise ValueError("Topic map evidence was superseded, corrected, withdrawn or replaced. Use --include-history.")

    rel_path = path.resolve().relative_to(project_root.resolve()).as_posix()
    if source_type == "topic_map_node":
        record = nodes_by_id[node_ids[0]]
        reconstructed = topic_map_node_hit(record, rel_path=rel_path, terms=[], score=0.0)
    elif source_type == "topic_map_edge":
        record = edge_records[edge_keys[0]][0]
        reconstructed = topic_map_edge_hit(
            record, rel_path=rel_path, terms=[], score=0.0, nodes_by_id=nodes_by_id,
        )
    else:
        path_edges = [topic_map_edge_ref(edge_records[key][0]) for key in edge_keys]
        reconstructed = topic_map_path_hit(
            node_ids, path_edges, nodes_by_id=nodes_by_id, rel_path=rel_path, score=0.0,
        )
        record = {"path_summary": reconstructed.snippet, "path_nodes": node_ids, "path_edges": path_edges}
    if reconstructed is None:
        raise ValueError("Invalid topic map edge. Search again.")
    return decode_hit_id(reconstructed.hit_id), record


def _saved_graph_path(hit: dict) -> tuple[list[str], list[tuple[str, str, str]]]:
    node_ids = hit.get("path_nodes")
    path_edges = hit.get("path_edges")
    if (not isinstance(node_ids, list) or len(node_ids) < 2
            or not all(isinstance(key, str) and key for key in node_ids)
            or not isinstance(path_edges, list) or len(path_edges) != len(node_ids) - 1
            or not all(isinstance(edge, dict) for edge in path_edges)):
        raise ValueError("Invalid topic map path. Search again.")
    edge_keys = [_edge_key(edge) for edge in path_edges]
    if any({source, target} != {left, right}
           for (source, target, _), left, right in zip(edge_keys, node_ids[:-1], node_ids[1:], strict=True)):
        raise ValueError("Invalid topic map path. Search again.")
    return node_ids, edge_keys


def _legacy_topic_map_replay_is_ambiguous(project_root: Path, current_keys: dict[str, str]) -> bool:
    paths = HarnessPaths(project_root=project_root)
    if not lifecycle_ledger_path(paths).exists():
        return False
    state = compute_atom_state(paths)
    for event_id, event in state.events.items():
        if state.event_status.get(event_id) != "approved":
            continue
        for atom_id in event.target_atom_ids:
            if (key := current_keys.get(f"{event.target_kind}:{atom_id}")) and key != event.target_key:
                return True
    return False


def _edge_key(edge: dict) -> tuple[str, str, str]:
    return (*_edge_endpoints(edge), str(edge.get("type", "")))


@dataclass(frozen=True)
class _CutoffView:
    hidden_refs: set[str]
    approved_events: set[str]


@dataclass(frozen=True)
class GraphFilter:
    """Traversal limits for graph search.

    ``edge_types``: follow/return only these edge types (None = all).
    ``direction``: follow edges out of, into, or both ways from the current node.
    ``include_history``: also follow edges marked ``historical`` (touching revised atoms).
    ``as_of``: judge "historical" at this time instead of by the stored edge status, so
    edges of atoms that were still active then are followed.
    ``hub_limit``: do not expand through nodes with more allowed edges than this.
    ``budget``: maximum hits added by neighbor expansion.
    """

    edge_types: frozenset[str] | None = None
    direction: str = "both"
    include_history: bool = False
    as_of: str | None = None
    hub_limit: int | None = DEFAULT_HUB_LIMIT
    budget: int = DEFAULT_GRAPH_BUDGET

    def allows(self, edge: dict[str, object], cutoff: "_CutoffView | None" = None) -> bool:
        if self.edge_types is not None and str(edge.get("type", "")) not in self.edge_types:
            return False
        if self.include_history:
            return True
        metadata = edge.get("metadata")
        if cutoff is not None:
            event_id = str(metadata.get("event_id", "")) if isinstance(metadata, dict) else ""
            if event_id and event_id not in cutoff.approved_events:
                return False  # ledger edge whose revision was not approved yet
            return not {str(edge.get("source", "")), str(edge.get("target", ""))} & cutoff.hidden_refs
        status = str(metadata.get("status", "active")) if isinstance(metadata, dict) else "active"
        return self.include_history or status != "historical"


def search_topic_map(
    terms: list[str],
    project_root: Path,
    *,
    wiki_root: Path | None = None,
    graph_depth: int = 0,
    graph_filter: GraphFilter | None = None,
    atom_sources: dict[str, list[dict] | None] | None = None,
    covered_nodes: set[str] | None = None,
    reviewed: tuple[dict[str, WithdrawnSession], set[str]] | None = None,
) -> list[RetrievalHit]:
    graph_filter = graph_filter or GraphFilter()
    if graph_filter.direction not in GRAPH_DIRECTIONS:
        raise ValueError(f"Unsupported graph direction: {graph_filter.direction!r}")
    cutoff = None
    if graph_filter.as_of and not graph_filter.include_history:
        paths = HarnessPaths(project_root=project_root)
        cutoff = _CutoffView(
            hidden_refs=inactive_atom_refs(paths, as_of=graph_filter.as_of),
            approved_events=approved_event_ids(paths, as_of=graph_filter.as_of),
        )
    index_dir = project_root / "data" / "index"
    if not index_dir.exists():
        return []
    visibility = None if graph_filter.include_history else _GraphVisibility(
        project_root, wiki_root, as_of=graph_filter.as_of, atom_sources=atom_sources, reviewed=reviewed,
    )
    hits_by_provenance: dict[str, RetrievalHit] = {}
    for path in sorted(index_dir.glob("topic_map*.json")):
        if not is_safe_project_artifact_path(path, project_root, "data", "index"):
            continue
        payload = load_json_object(path)
        if not payload:
            continue
        rel_path = path.relative_to(project_root).as_posix()
        nodes = [node for node in payload.get("nodes", []) if isinstance(node, dict)]
        edges = [edge for edge in payload.get("edges", []) if isinstance(edge, dict)]
        node_scores = {id(node): score_text(json_search_text(node), terms) for node in nodes}
        edge_scores = {id(edge): score_text(json_search_text(edge), terms) for edge in edges}
        if visibility is not None:
            # Direct lookups only need to verify the sources they could return.
            # Explicit graph traversal can reach other nodes through unscored edges.
            aggregate_scope = None if graph_depth else {
                str(node.get("node_id", "")) for node in nodes if node_scores[id(node)] > 0
            } | {key for edge in edges if edge_scores[id(edge)] > 0 for key in _edge_endpoints(edge)}
            nodes, edges = visibility.current(nodes, edges, aggregate_scope=aggregate_scope)
        edges = [edge for edge in edges if graph_filter.allows(edge, cutoff)]
        nodes_by_id = {str(node.get("node_id", "")): node for node in nodes if str(node.get("node_id", ""))}
        seed_node_ids: set[str] = set()

        for node in nodes:
            # Knowledge search already returns these grouped statements. Keep
            # nodes in the graph for edge validation and traversal.
            if not graph_depth and covered_nodes and str(node.get("node_id", "")) in covered_nodes:
                continue
            score = node_scores[id(node)]
            if score <= 0:
                continue
            hit = topic_map_node_hit(node, rel_path=rel_path, terms=terms, score=score)
            add_hit_once(hits_by_provenance, hit)
            seed_node_ids.add(str(node.get("node_id", "")))

        for edge in edges:
            score = edge_scores[id(edge)]
            if score <= 0:
                continue
            hit = topic_map_edge_hit(edge, rel_path=rel_path, terms=terms, score=score, nodes_by_id=nodes_by_id)
            if hit is None:
                continue
            add_hit_once(hits_by_provenance, hit)
            seed_node_ids.add(str(edge.get("source", "")))
            seed_node_ids.add(str(edge.get("target", "")))

        if graph_depth > 0 and seed_node_ids:
            add_topic_map_neighbors(
                hits_by_provenance,
                seed_node_ids=seed_node_ids,
                nodes_by_id=nodes_by_id,
                edges=edges,
                rel_path=rel_path,
                terms=terms,
                depth=graph_depth,
                direction=graph_filter.direction,
                hub_limit=graph_filter.hub_limit,
                budget=graph_filter.budget,
            )
    return list(hits_by_provenance.values())


def topic_map_node_hit(
    node: dict[str, object],
    *,
    rel_path: str,
    terms: list[str],
    score: float,
) -> RetrievalHit:
    node_id = str(node.get("node_id", ""))
    node_type = str(node.get("type", ""))
    title = str(node.get("label") or node_id)
    provenance = [f"topic-map-node:{node_id}"]
    payload = {
        "source_type": "topic_map_node",
        "source_path": rel_path,
        "node_id": node_id,
        "node_type": node_type,
        "title": title,
        "provenance": provenance,
    }
    if key := _graph_atom_key(node):
        payload["atom_keys"] = {node_id: key}
    return RetrievalHit(
        hit_id=encode_hit_id(payload),
        source_type="topic_map_node",
        source_path=rel_path,
        title=title,
        snippet=make_snippet(json_search_text(node), terms),
        score=score,
        provenance=provenance,
    )


def topic_map_edge_hit(
    edge: dict[str, object],
    *,
    rel_path: str,
    terms: list[str],
    score: float,
    nodes_by_id: dict | None = None,
) -> RetrievalHit | None:
    source = str(edge.get("source", ""))
    target = str(edge.get("target", ""))
    edge_type = str(edge.get("type", ""))
    if not source or not target or not edge_type:
        return None
    title = f"{source} --{edge_type}--> {target}"
    provenance = [f"topic-map-edge:{source}->{target}:{edge_type}"]
    payload = {
        "source_type": "topic_map_edge",
        "source_path": rel_path,
        "edge_source": source,
        "edge_target": target,
        "edge_type": edge_type,
        "title": title,
        "provenance": provenance,
    }
    if atom_keys := _graph_atom_keys((source, target), nodes_by_id or {}):
        payload["atom_keys"] = atom_keys
    return RetrievalHit(
        hit_id=encode_hit_id(payload),
        source_type="topic_map_edge",
        source_path=rel_path,
        title=title,
        snippet=make_snippet(json_search_text(edge), terms),
        score=score,
        provenance=provenance,
    )


def add_topic_map_neighbors(
    hits_by_provenance: dict[str, RetrievalHit],
    *,
    seed_node_ids: set[str],
    nodes_by_id: dict[str, dict[str, object]],
    edges: list[dict[str, object]],
    rel_path: str,
    terms: list[str],
    depth: int,
    direction: str = "both",
    hub_limit: int | None = None,
    budget: int | None = None,
) -> None:
    degree: dict[str, int] = {}
    for edge in edges:
        for endpoint in (str(edge.get("source", "")), str(edge.get("target", ""))):
            degree[endpoint] = degree.get(endpoint, 0) + 1
    remaining = [budget if budget is not None else -1]

    def add(hit: RetrievalHit) -> bool:
        if remaining[0] == 0:
            return False
        key = hit.provenance[0] if hit.provenance else hit.hit_id
        if key not in hits_by_provenance:
            remaining[0] -= 1
        add_hit_once(hits_by_provenance, hit)
        return True

    visited = {node_id for node_id in seed_node_ids if node_id}
    frontier: list[tuple[str, list[str], list[dict[str, object]]]] = [
        (node_id, [node_id], []) for node_id in sorted(visited)
    ]
    neighbor_score = 0.1
    path_score = 0.05
    for _step in range(max(0, depth)):
        next_frontier: list[tuple[str, list[str], list[dict[str, object]]]] = []
        for current_node_id, path_nodes, path_edges in frontier:
            if hub_limit is not None and degree.get(current_node_id, 0) > hub_limit:
                continue  # hubs (seeds included) are returned but not expanded
            for edge in edges:
                source = str(edge.get("source", ""))
                target = str(edge.get("target", ""))
                edge_type = str(edge.get("type", ""))
                if not source or not target or not edge_type:
                    continue
                if source == current_node_id and direction in {"both", "out"}:
                    next_node_id = target
                elif target == current_node_id and direction in {"both", "in"}:
                    next_node_id = source
                else:
                    continue

                edge_hit = topic_map_edge_hit(
                    edge, rel_path=rel_path, terms=terms, score=neighbor_score, nodes_by_id=nodes_by_id,
                )
                if edge_hit is not None and not add(edge_hit):
                    return
                for node_id in (source, target):
                    if node_id in nodes_by_id:
                        node_hit = topic_map_node_hit(
                            nodes_by_id[node_id],
                            rel_path=rel_path,
                            terms=terms,
                            score=neighbor_score,
                        )
                        if not add(node_hit):
                            return

                if next_node_id in path_nodes:
                    continue
                next_path_nodes = [*path_nodes, next_node_id]
                next_path_edges = [*path_edges, topic_map_edge_ref(edge)]
                if next_path_edges:
                    path_hit = topic_map_path_hit(
                        next_path_nodes,
                        next_path_edges,
                        nodes_by_id=nodes_by_id,
                        rel_path=rel_path,
                        score=path_score + len(next_path_edges) * 0.001,
                    )
                    if not add(path_hit):
                        return
                is_hub = hub_limit is not None and degree.get(next_node_id, 0) > hub_limit
                if next_node_id not in visited and not is_hub:
                    next_frontier.append((next_node_id, next_path_nodes, next_path_edges))
                    visited.add(next_node_id)
        frontier = next_frontier
        if not frontier:
            break


def topic_map_edge_ref(edge: dict[str, object]) -> dict[str, str]:
    return {
        "source": str(edge.get("source", "")),
        "target": str(edge.get("target", "")),
        "type": str(edge.get("type", "")),
    }


def topic_map_path_hit(
    path_nodes: list[str],
    path_edges: list[dict[str, object]],
    *,
    nodes_by_id: dict[str, dict[str, object]],
    rel_path: str,
    score: float,
) -> RetrievalHit:
    title = " → ".join(topic_map_node_type(node_id, nodes_by_id) for node_id in path_nodes)
    path_summary = format_topic_map_path(path_nodes, path_edges)
    provenance = [f"topic-map-path:{'->'.join(path_nodes)}"]
    payload = {
        "source_type": "topic_map_path",
        "source_path": rel_path,
        "path_nodes": path_nodes,
        "path_edges": path_edges,
        "path_summary": path_summary,
        "title": title,
        "provenance": provenance,
    }
    if atom_keys := _graph_atom_keys(path_nodes, nodes_by_id):
        payload["atom_keys"] = atom_keys
    return RetrievalHit(
        hit_id=encode_hit_id(payload),
        source_type="topic_map_path",
        source_path=rel_path,
        title=title,
        snippet=path_summary,
        score=score,
        provenance=provenance,
    )


def topic_map_node_type(node_id: str, nodes_by_id: dict[str, dict[str, object]]) -> str:
    node = nodes_by_id.get(node_id)
    if node is not None and str(node.get("type", "")):
        return str(node.get("type", ""))
    return node_id.split(":", 1)[0]


def format_topic_map_path(path_nodes: list[str], path_edges: list[dict[str, object]]) -> str:
    if not path_nodes:
        return ""
    pieces = [path_nodes[0]]
    current = path_nodes[0]
    for edge, next_node in zip(path_edges, path_nodes[1:]):
        source = str(edge.get("source", ""))
        target = str(edge.get("target", ""))
        edge_type = str(edge.get("type", ""))
        if current == source and next_node == target:
            pieces.append(f"--{edge_type}--> {next_node}")
        elif current == target and next_node == source:
            pieces.append(f"<--{edge_type}-- {next_node}")
        else:
            pieces.append(f"--{edge_type}-- {next_node}")
        current = next_node
    return " ".join(pieces)


def add_hit_once(hits_by_provenance: dict[str, RetrievalHit], hit: RetrievalHit) -> None:
    key = hit.provenance[0] if hit.provenance else hit.hit_id
    existing = hits_by_provenance.get(key)
    if existing is None or hit.score > existing.score:
        hits_by_provenance[key] = hit


def find_topic_map_node(path: Path, node_id: str) -> dict[str, object]:
    payload = load_json_object(path)
    if payload is None:
        raise ValueError(f"Expected topic map object in {path}")
    for node in payload.get("nodes", []):
        if isinstance(node, dict) and str(node.get("node_id", "")) == node_id:
            return node
    raise KeyError(f"Missing topic map node_id={node_id!r} in {path}")


def find_topic_map_edge(path: Path, *, source: str, target: str, edge_type: str) -> dict[str, object]:
    payload = load_json_object(path)
    if payload is None:
        raise ValueError(f"Expected topic map object in {path}")
    for edge in payload.get("edges", []):
        if not isinstance(edge, dict):
            continue
        if (
            str(edge.get("source", "")) == source
            and str(edge.get("target", "")) == target
            and str(edge.get("type", "")) == edge_type
        ):
            return edge
    raise KeyError(f"Missing topic map edge {source!r}->{target!r}:{edge_type!r} in {path}")
