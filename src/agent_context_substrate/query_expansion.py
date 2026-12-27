"""Query expansion and Reciprocal Rank Fusion for paraphrased or cross-language queries.

Lexical and FTS search miss a query worded differently from the stored text
("세션 시작 때 이전 작업 불러오기" vs "SessionStart recovery brief"). An LLM rewrites the
query into a few alternatives (paraphrase, the other language, key terms); each
is searched, and the ranked lists are merged with Reciprocal Rank Fusion (RRF):
a hit scores ``sum(weight / (k + rank))`` over the lists it appears in, so hits
that several phrasings agree on rise, without comparing raw scores across lists.
Rewrites are cached by query so repeated searches cost no extra LLM call.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
import hashlib
import json
import re

from .token_telemetry import telemetry_context
from .token_budget import BudgetExceeded
from .llm_runtime import LLMInputSafetyOptions, prepare_llm_request
from .conversation_index import MAX_PER_SESSION
from .knowledge_relevance import KnowledgeQuery
from .retrieval import search_knowledge
from .retrieval_types import RetrievalHit


QueryExpander = Callable[[str], list[str]]
RRF_K = 60
ORIGINAL_QUERY_WEIGHT = 1.0
EXPANSION_WEIGHT = 0.8
MAX_EXPANSIONS = 3
EXPANSION_MODES = ("off", "auto", "codex-cli", "claude-cli")
_CACHE_VERSION = "query-expansion-v1"


def exact_match(query: str, hits: Sequence[RetrievalHit]) -> bool:
    """Do not spend a rewrite on a resolved title or an exact code identifier."""
    needle = " ".join(query.split())
    if not needle:
        return False
    identifier = re.fullmatch(r"[\w.-]+", needle) and re.search(r"[_.0-9-]|[a-z][A-Z]", needle)
    for hit in hits:
        if needle.casefold() == " ".join(hit.title.split()).casefold():
            return True
        if identifier and re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", hit.title + " " + hit.snippet):
            return True
    return False


def reciprocal_rank_fusion(
    ranked_lists: Sequence[Sequence[RetrievalHit]],
    *,
    weights: Sequence[float] | None = None,
    k: int = RRF_K,
    limit: int | None = None,
) -> list[RetrievalHit]:
    """Merge ranked hit lists by hit_id; the fused score replaces each hit's score."""

    scores: dict[str, float] = {}
    best: dict[str, tuple[int, RetrievalHit]] = {}
    for index, hits in enumerate(ranked_lists):
        weight = weights[index] if weights is not None else 1.0
        for rank, hit in enumerate(hits, start=1):
            scores[hit.hit_id] = scores.get(hit.hit_id, 0.0) + weight / (k + rank)
            if hit.hit_id not in best or rank < best[hit.hit_id][0]:
                best[hit.hit_id] = (rank, hit)
    ordered = sorted(scores, key=lambda hit_id: (-scores[hit_id], best[hit_id][0], hit_id))
    fused = [replace(best[hit_id][1], score=round(scores[hit_id], 6)) for hit_id in ordered]
    return fused[:limit] if limit is not None else fused


def search_with_expansions(
    query: str,
    *,
    expansions: Sequence[str],
    limit: int = 5,
    search: Callable[..., list[RetrievalHit]] = search_knowledge,
    **kwargs: Any,
) -> list[RetrievalHit]:
    """Search the query and each rewrite, then fuse the lists with RRF.

    With no rewrites this is a plain search. When the original query finds nothing,
    the rewrites alone are not trusted to answer it: nothing is returned, so a
    question the knowledge base cannot answer still abstains.
    """

    rewrites = _distinct_rewrites(query, expansions)
    primary = search(query, limit=limit * 2 if rewrites else limit, **kwargs)
    if not rewrites:
        return primary
    if not primary:
        return []
    # A rewrite can recover vocabulary but must not silently change the
    # platform, unit or moment being asked about. A broader rewrite may
    # still support an existing match, using the original focused preview.
    intent = KnowledgeQuery.parse(query)
    scope = intent.scope
    constrained = (kwargs.get("mode") or "knowledge").strip().lower() in {"knowledge", "conversation"} and (
        scope.requested or scope.quantitative or scope.ordinals or scope.channels or scope.floors
        or scope.counts or scope.historical or intent.temporal or intent.signals.medium or intent.signals.subject
        or intent.asks_for_date or intent.asks_for_code or intent.part_field or intent.requires_identifier
    )
    originals = {hit.hit_id: hit for hit in primary}
    lists = [primary]
    for rewrite in rewrites:
        extra = search(rewrite, limit=limit * 2, **kwargs)
        if constrained:
            alternative = KnowledgeQuery.parse(rewrite)
            # Punctuation can change without changing the requested evidence.
            # New scope fields are constraints by default, including any
            # second quantity, device number or explicitly requested history.
            compatible = (
                scope == replace(alternative.scope, single_question=scope.single_question)
                and intent.temporal == alternative.temporal
                and intent.asks_for_date == alternative.asks_for_date
                and intent.asks_for_event_date == alternative.asks_for_event_date
                and intent.asks_for_production_date == alternative.asks_for_production_date
                and intent.asks_for_approved_date == alternative.asks_for_approved_date
                and intent.asks_for_code == alternative.asks_for_code
                and intent.part_field == alternative.part_field
                and intent.signals.medium == alternative.signals.medium
                and intent.signals.subject == alternative.signals.subject
                and intent.identifiers <= alternative.identifiers
            )
            extra = [originals.get(h.hit_id, h) for h in extra if compatible or h.hit_id in originals]
        lists.append(extra)
    weights = [ORIGINAL_QUERY_WEIGHT] + [EXPANSION_WEIGHT] * len(rewrites)
    if kwargs.get("mode") != "conversation":
        return reciprocal_rank_fusion(lists, weights=weights, limit=limit)
    # Different rewrites can select different passages from one thread.
    # Keep the public per-session bound after merging them as well.
    per_session = kwargs.get("per_session") or MAX_PER_SESSION
    counts: dict[str, int] = {}
    result = []
    for hit in reciprocal_rank_fusion(lists, weights=weights):
        source = hit.source_path.rpartition(":")[0]
        if counts.get(source, 0) < per_session:
            result.append(hit)
            counts[source] = counts.get(source, 0) + 1
    return result[:limit]


class CachedQueryExpander:
    """Wrap an expander with a JSON cache under data/cache, keyed by the query text."""

    def __init__(self, expander: QueryExpander, *, cache_path: Path | None, label: str = "") -> None:
        self.expander = expander
        self.cache_path = cache_path
        self.label = label
        self._cache: dict[str, list[str]] | None = None
        self.calls = 0
        self.failures = 0

    def __call__(self, query: str) -> list[str]:
        cache = self._load()
        key = hashlib.sha256(f"{_CACHE_VERSION}\n{self.label}\n{query}".encode("utf-8")).hexdigest()
        if key in cache:
            return list(cache[key])
        self.calls += 1
        try:
            rewrites = _distinct_rewrites(query, self.expander(query))
        except Exception:
            # An unavailable LLM means a plain search, never a failed one; don't cache it.
            self.failures += 1
            return []
        cache[key] = rewrites
        self._save()
        return list(rewrites)

    def _load(self) -> dict[str, list[str]]:
        if self._cache is None:
            self._cache = {}
            if self.cache_path is not None:
                try:
                    payload = json.loads(self.cache_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    payload = {}
                if isinstance(payload, dict):
                    self._cache = {
                        str(key): [str(item) for item in value]
                        for key, value in payload.items()
                        if isinstance(value, list)
                    }
        return self._cache

    def _save(self) -> None:
        if self.cache_path is None or self._cache is None:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.cache_path.with_suffix(".tmp")
            temp.write_text(json.dumps(self._cache, ensure_ascii=False, indent=1), encoding="utf-8")
            temp.replace(self.cache_path)
        except OSError:
            return


def default_expansion_cache_path(project_root: Path | str) -> Path:
    return Path(project_root) / "data" / "cache" / "query_expansions.json"


def build_cli_query_expander(
    *,
    mode: str,
    project_root: Path | str,
    llm_cli: str = "claude",
    codex_command: str | None = None,
    claude_command: str | None = None,
    claude_model: str | None = None,
    timeout_seconds: int = 60,
    llm_safety: LLMInputSafetyOptions | None = None,
) -> QueryExpander | None:
    """An expander backed by ``codex exec`` or ``claude -p``; ``auto`` tries llm_cli first, then the other."""

    from .claude_exec import DEFAULT_CLAUDE_MODEL, ClaudeExecRuntime, resolve_claude_command
    from .codex_cli import resolve_codex_command
    from .codex_exec import CodexExecRuntime

    normalized = mode.strip().lower()
    if normalized == "off":
        return None
    safety = llm_safety or LLMInputSafetyOptions()
    root = Path(project_root)

    def run(runtime: Any, label: str) -> QueryExpander:
        def expand(query: str) -> list[str]:
            request = prepare_llm_request({"kind": "query-expansion", "query": query}, safety=safety)
            payload = runtime.run_structured(
                prompt=_expansion_prompt(str(request.get("query") or "")),
                schema=_expansion_schema(),
                schema_filename="query-expansion-schema.json",
                error_label=f"{label} query expansion",
            )
            queries = payload.get("queries") if isinstance(payload, dict) else None
            return [str(item) for item in queries] if isinstance(queries, list) else []

        return expand

    def codex() -> QueryExpander:
        return run(
            CodexExecRuntime(codex_command=codex_command, project_root=root, timeout_seconds=timeout_seconds),
            "codex-cli",
        )

    def claude() -> QueryExpander:
        return run(
            ClaudeExecRuntime(
                claude_command=claude_command,
                project_root=root,
                timeout_seconds=timeout_seconds,
                model=claude_model or DEFAULT_CLAUDE_MODEL,
            ),
            "claude-cli",
        )

    if normalized == "codex-cli":
        return codex()
    if normalized == "claude-cli":
        return claude()
    if normalized != "auto":
        raise ValueError(f"unsupported query expansion mode {mode!r}; expected one of {EXPANSION_MODES}")
    order = ["claude", "codex"] if llm_cli.strip().lower() == "claude" else ["codex", "claude"]
    available: list[QueryExpander] = []
    for name in order:
        if name == "claude" and resolve_claude_command(claude_command):
            available.append(claude())
        if name == "codex" and resolve_codex_command(codex_command):
            available.append(codex())
    if not available:
        return None

    def first_that_works(query: str) -> list[str]:
        error: Exception | None = None
        for index, expander in enumerate(available):
            try:
                with telemetry_context(fallback=index > 0, attempt=index + 1):
                    return expander(query)
            except BudgetExceeded:
                raise
            except Exception as exc:  # try the next CLI
                error = exc
        raise error or RuntimeError("no query expander available")

    return first_that_works


def _distinct_rewrites(query: str, rewrites: Sequence[str]) -> list[str]:
    seen = {" ".join(query.split()).casefold()}
    distinct: list[str] = []
    for rewrite in rewrites:
        text = " ".join(str(rewrite).split())[:300]
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            distinct.append(text)
        if len(distinct) >= MAX_EXPANSIONS:
            break
    return distinct


def _expansion_prompt(query: str) -> str:
    return (
        "You rewrite search queries for a personal knowledge base built from coding-agent sessions "
        "(Korean and English notes, wiki pages, decisions, file names). Do not answer the query and do not "
        "use tools.\n\n"
        f"Query: {json.dumps(query, ensure_ascii=False)}\n\n"
        f"Return JSON with up to {MAX_EXPANSIONS} alternative queries in \"queries\": one paraphrase with "
        "different words, one in the other language (Korean <-> English), and one with only the key technical "
        "terms, identifiers or names. Keep each under 20 words and keep the meaning."
    )


def _expansion_schema() -> dict[str, object]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "queries": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_EXPANSIONS},
        },
        "required": ["queries"],
    }


def add_expansion_arguments(parser: Any) -> None:
    parser.add_argument(
        "--expand",
        choices=EXPANSION_MODES,
        default="off",
        help="Rewrite the query with an LLM (paraphrase, other language, key terms) and fuse the results with RRF",
    )
    parser.add_argument(
        "--llm-cli", choices=["claude", "codex"], default=None, help="CLI tried first by --expand auto (default: setup-claude's)"
    )
    parser.add_argument("--claude-cli-command", default=None, help="Claude Code executable for --expand")
    parser.add_argument("--codex-cli-command", default=None, help="Codex executable for --expand")
    parser.add_argument(
        "--expansions-file",
        default=None,
        help="JSON object mapping a query to its rewrites; used instead of an LLM (reproducible evaluation)",
    )


def expander_from_args(args: Any, *, project_root: Path | str) -> CachedQueryExpander | None:
    expansions_file = getattr(args, "expansions_file", None)
    if expansions_file:
        table = json.loads(Path(expansions_file).read_text(encoding="utf-8"))
        if not isinstance(table, dict):
            raise ValueError("--expansions-file must hold a JSON object of query -> list of rewrites")
        fixed = {" ".join(str(key).split()): [str(item) for item in value] for key, value in table.items()}
        return CachedQueryExpander(lambda query: fixed.get(" ".join(query.split()), []), cache_path=None, label="file")
    mode = str(getattr(args, "expand", "off") or "off")
    if mode == "off":
        return None
    installed = _installed_claude_settings()
    expander = build_cli_query_expander(
        mode=mode,
        project_root=project_root,
        llm_cli=str(getattr(args, "llm_cli", None) or installed.get("llm_cli") or "claude"),
        codex_command=getattr(args, "codex_cli_command", None),
        claude_command=getattr(args, "claude_cli_command", None) or installed.get("claude_cli_command"),
        claude_model=installed.get("claude_model"),
    )
    if expander is None:
        return None
    from .search_index import source_fingerprint
    from .codex_exec import DEFAULT_CODEX_MODEL
    from .claude_exec import DEFAULT_CLAUDE_MODEL
    ledger = Path(project_root) / "data/atoms/lifecycle.jsonl"
    namespace = [
        mode, str(Path(project_root).resolve()), installed.get("claude_model") or DEFAULT_CLAUDE_MODEL,
        DEFAULT_CODEX_MODEL, getattr(args,"llm_cli",None) or installed.get("llm_cli"),
        _expansion_prompt(""), _expansion_schema(), hashlib.sha256(ledger.read_bytes()).hexdigest() if ledger.exists() else "",
        source_fingerprint(Path(project_root), Path(getattr(args,"wiki_root",None) or Path(project_root)/"wiki")),
    ]
    return CachedQueryExpander(expander, cache_path=default_expansion_cache_path(project_root),
                               label=hashlib.sha256(json.dumps(namespace,sort_keys=True).encode()).hexdigest())


def _installed_claude_settings() -> dict[str, str]:
    """llm_cli / claude_cli_command / claude_model from setup-claude's config, if installed."""

    try:
        from .claude_runtime_config import load_claude_runtime_config, resolve_claude_config_path

        config = load_claude_runtime_config(resolve_claude_config_path())
    except Exception:
        return {}
    return {
        key: str(config[key]) for key in ("llm_cli", "claude_cli_command", "claude_model") if config.get(key)
    }
