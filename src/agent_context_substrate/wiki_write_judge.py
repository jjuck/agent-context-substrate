from __future__ import annotations

from .token_telemetry import record_fallback, telemetry_context, router_attempt

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
import difflib
import json

from .claude_exec import DEFAULT_CLAUDE_MODEL, ClaudeExecRuntime, resolve_claude_command
from .codex_cli import resolve_codex_command
from .codex_exec import DEFAULT_CODEX_MODEL, CodexExecRuntime
from .llm_runtime import (
    AgentLLMRouter,
    LLMInputSafetyOptions,
    prepare_llm_request,
)
from .promotions import PromotionCandidate
from .safe_paths import safe_artifact_stem, safe_child_path
from .wiki_patches import WikiPatchProposal
from .wiki_review_metrics import is_transient_judge_error, record_patch_judge_review


WIKI_WRITE_JUDGE_SCHEMA_VERSION = "wiki_write_judge_v1"
WIKI_WRITE_DECISIONS = {"skip", "propose_only", "apply_managed", "apply_flexible", "review_required"}
WIKI_WRITE_ISSUE_SEVERITIES = {"info", "warning", "error"}
WIKI_WRITE_JUDGE_MODES = {"off", "hybrid", "auto", "codex-cli", "claude-cli"}
WIKI_AUTO_MODES = {"off", "propose", "apply-managed", "apply-flexible"}
_JUDGE_DIFF_TRUNCATION_MARKER = "...<MORE_CHANGED_LINES_OMITTED>"
_JUDGE_DIFF_CONTEXT_LINES = 2
# Room left for sanitizer growth (redaction markers) and the diff keys themselves.
_JUDGE_DIFF_BUDGET_MARGIN = 800
_JUDGE_MIN_DIFF_CHARS = 200
_JUDGE_TEXT_FIELD_CHARS = 700
_JUDGE_RATIONALE_CHARS = 900
_JUDGE_EVIDENCE_ITEMS = 8
_JUDGE_EVIDENCE_REF_CHARS = 180
_JUDGE_TEXT_TRUNCATION_MARKER = "...<TRUNCATED_FOR_JUDGE>"


@dataclass(frozen=True)
class WikiWriteIssue:
    code: str
    severity: str
    field: str
    message: str
    evidence_refs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "field": self.field,
            "message": self.message,
            "evidence_refs": list(self.evidence_refs),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "WikiWriteIssue":
        if not isinstance(payload, dict):
            raise ValueError("wiki write judge issue must be an object")
        code = str(payload.get("code") or "").strip()
        message = str(payload.get("message") or "").strip()
        if not code:
            raise ValueError("wiki write judge issue code must be non-empty")
        if not message:
            raise ValueError("wiki write judge issue message must be non-empty")
        severity = str(payload.get("severity") or "warning")
        if severity not in WIKI_WRITE_ISSUE_SEVERITIES:
            severity = "warning"
        evidence_refs = payload.get("evidence_refs", [])
        if not isinstance(evidence_refs, list):
            raise ValueError("wiki write judge issue evidence_refs must be a list")
        if any(not isinstance(ref, str) or not ref.strip() for ref in evidence_refs):
            raise ValueError("wiki write judge issue evidence_refs must contain non-empty strings")
        return cls(
            code=code,
            severity=severity,
            field=str(payload.get("field") or ""),
            message=message,
            evidence_refs=list(evidence_refs),
        )


@dataclass(frozen=True)
class WikiWriteDecision:
    ok: bool
    score: float
    decision: str
    candidate_ids: list[str]
    issues: list[WikiWriteIssue]
    rationale: str
    metadata: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        metadata = dict(self.metadata)
        metadata.setdefault("schema_version", WIKI_WRITE_JUDGE_SCHEMA_VERSION)
        return {
            "ok": self.ok,
            "score": self.score,
            "decision": self.decision,
            "candidate_ids": list(self.candidate_ids),
            "issues": [issue.to_dict() for issue in self.issues],
            "rationale": self.rationale,
            "metadata": metadata,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "WikiWriteDecision":
        decision = str(payload["decision"])
        if decision not in WIKI_WRITE_DECISIONS:
            raise ValueError(f"Unsupported wiki write judge decision: {decision}")
        ok = _coerce_bool(payload.get("ok"), default=decision in {"apply_managed", "apply_flexible", "propose_only"})
        raw_candidate_ids = payload.get("candidate_ids", [])
        if not isinstance(raw_candidate_ids, list):
            raise ValueError("wiki write judge candidate_ids must be a list")
        raw_issues = payload.get("issues", [])
        if not isinstance(raw_issues, list):
            raise ValueError("wiki write judge issues must be a list")
        issues = [WikiWriteIssue.from_dict(item) for item in raw_issues]
        if ok and decision in {"review_required", "skip"}:
            ok = False
        if ok and any(issue.severity == "error" for issue in issues):
            raise ValueError("wiki write judge approved decision cannot include error issues")
        rationale = str(payload.get("rationale") or "").strip()
        if not rationale:
            raise ValueError("wiki write judge rationale must be non-empty")
        metadata = dict(payload.get("metadata") or {})
        metadata.setdefault("schema_version", WIKI_WRITE_JUDGE_SCHEMA_VERSION)
        return cls(
            ok=ok,
            score=_coerce_score(payload["score"]),
            decision=decision,
            candidate_ids=[str(candidate_id) for candidate_id in raw_candidate_ids],
            issues=issues,
            rationale=rationale,
            metadata=metadata,
        )

    def approved_for_auto_apply(self, wiki_auto_mode: str) -> bool:
        normalized = normalize_wiki_auto_mode(wiki_auto_mode)
        if not self.ok:
            return False
        if normalized == "apply-flexible":
            return self.decision == "apply_flexible"
        if normalized == "apply-managed":
            return self.decision == "apply_managed"
        return False


class CodexCliWikiWriteJudgeRouter:
    def __init__(
        self,
        *,
        codex_command: str | None = None,
        project_root: Path | str,
        timeout_seconds: int = 90,
        routing_hints: dict[str, object] | None = None,
        llm_safety: LLMInputSafetyOptions | None = None,
    ) -> None:
        self.codex_command = codex_command
        self.project_root = Path(project_root)
        self.timeout_seconds = timeout_seconds
        self.routing_hints = dict(routing_hints or {})
        self.llm_safety = llm_safety or LLMInputSafetyOptions()

    def __call__(self, request: dict[str, object]) -> dict[str, object]:
        prepared_request = prepare_llm_request(request, safety=self.llm_safety)
        request_json = json.dumps(prepared_request, ensure_ascii=False, sort_keys=True)
        runtime = CodexExecRuntime(
            codex_command=self.codex_command,
            project_root=self.project_root,
            timeout_seconds=self.timeout_seconds,
            model=str(self.routing_hints.get("model") or DEFAULT_CODEX_MODEL),
        )
        return runtime.run_structured(
            prompt=_wiki_write_prompt(request_json=request_json),
            schema=_wiki_write_decision_json_schema(),
            schema_filename="wiki-write-judge-schema.json",
            error_label="codex-cli wiki write judge",
        )


class ClaudeCliWikiWriteJudgeRouter:
    def __init__(
        self,
        *,
        claude_command: str | None = None,
        project_root: Path | str,
        timeout_seconds: int = 90,
        routing_hints: dict[str, object] | None = None,
        llm_safety: LLMInputSafetyOptions | None = None,
    ) -> None:
        self.claude_command = claude_command
        self.project_root = Path(project_root)
        self.timeout_seconds = timeout_seconds
        self.routing_hints = dict(routing_hints or {})
        self.llm_safety = llm_safety or LLMInputSafetyOptions()

    def __call__(self, request: dict[str, object]) -> dict[str, object]:
        prepared_request = prepare_llm_request(request, safety=self.llm_safety)
        request_json = json.dumps(prepared_request, ensure_ascii=False, sort_keys=True)
        runtime = ClaudeExecRuntime(
            claude_command=self.claude_command,
            project_root=self.project_root,
            timeout_seconds=self.timeout_seconds,
            model=str(self.routing_hints.get("claude_model") or "") or DEFAULT_CLAUDE_MODEL,
        )
        return runtime.run_structured(
            prompt=_wiki_write_prompt(request_json=request_json),
            schema=_wiki_write_decision_json_schema(),
            error_label="claude-cli wiki write judge",
        )


class FallbackJudgeRouter:
    """Try each router in order; the first answer wins, the last error is raised."""

    def __init__(self, routers: list[AgentLLMRouter]) -> None:
        self.routers = list(routers)

    def __call__(self, request: dict[str, object]) -> dict[str, object]:
        error: Exception | None = None
        for index, router in enumerate(self.routers):
            try:
                with telemetry_context(fallback=index > 0, attempt=index + 1):
                    return router(request)
            except Exception as exc:  # noqa: BLE001 - next CLI gets its turn
                # Provider unavailability permits a different CLI. It is not a
                # transient error warranting another call to the same provider.
                unavailable = isinstance(exc, RuntimeError) and any(token in str(exc).lower() for token in (
                    "not logged in", "authentication", "unauthorized", "command was not found", "worker unavailable",
                ))
                if not is_transient_judge_error(exc) and not unavailable:
                    raise
                error = exc
        raise error or RuntimeError("no wiki write judge router available")


def build_cli_judge_router(
    *,
    mode: str,
    routing_hints: dict[str, object] | None,
    llm_safety: LLMInputSafetyOptions | None,
) -> AgentLLMRouter | None:
    """Router for ``codex-cli``, ``claude-cli`` or ``auto`` (preference from ``llm_cli``)."""

    hints = dict(routing_hints or {})
    project_root = Path(str(hints.get("codex_project_root") or Path.cwd()))
    timeout = _positive_int_hint(hints, "codex_timeout_seconds", default=90)
    safety = llm_safety or LLMInputSafetyOptions()
    codex_command = str(hints["codex_cli_command"]) if hints.get("codex_cli_command") else None
    claude_command = str(hints.get("claude_cli_command") or "") or None

    def codex() -> AgentLLMRouter:
        return CodexCliWikiWriteJudgeRouter(
            codex_command=codex_command, project_root=project_root, timeout_seconds=timeout,
            routing_hints=hints, llm_safety=safety,
        )

    def claude() -> AgentLLMRouter:
        return ClaudeCliWikiWriteJudgeRouter(
            claude_command=claude_command, project_root=project_root, timeout_seconds=timeout,
            routing_hints=hints, llm_safety=safety,
        )

    if mode == "codex-cli":
        return codex()
    if mode == "claude-cli":
        return claude()
    if mode != "auto":
        return None
    if str(hints.get("llm_cli") or "codex").strip().lower() != "claude":
        return codex()  # existing behaviour: auto means the Codex CLI
    routers: list[AgentLLMRouter] = []
    if resolve_claude_command(claude_command):
        routers.append(claude())
    if resolve_codex_command(codex_command):
        routers.append(codex())
    if not routers:
        return None
    return routers[0] if len(routers) == 1 else FallbackJudgeRouter(routers)


def normalize_wiki_auto_mode(mode: str | None) -> str:
    normalized = (mode or "off").strip().lower()
    if normalized not in WIKI_AUTO_MODES:
        raise ValueError(f"Unsupported wiki_auto_mode={mode!r}; expected one of {sorted(WIKI_AUTO_MODES)}")
    return normalized


def normalize_wiki_write_judge_mode(mode: str | None) -> str:
    normalized = (mode or "off").strip().lower()
    if normalized not in WIKI_WRITE_JUDGE_MODES:
        raise ValueError(f"Unsupported wiki_write_judge_mode={mode!r}; expected one of {sorted(WIKI_WRITE_JUDGE_MODES)}")
    return normalized


def evaluate_wiki_write_with_judge(
    *,
    packet_id: str,
    candidates: list[PromotionCandidate],
    proposal: WikiPatchProposal,
    mode: str = "off",
    router: AgentLLMRouter | None = None,
    routing_hints: dict[str, object] | None = None,
    min_score: float = 0.85,
    llm_safety: LLMInputSafetyOptions | None = None,
) -> WikiWriteDecision:
    normalized_mode = normalize_wiki_write_judge_mode(mode)
    if not candidates or not proposal.operations:
        return _skip_decision(reason="No pending promotion candidates produced wiki patch operations.")
    if normalized_mode == "off":
        return _review_required_decision(
            code="judge_disabled",
            message="Wiki write judge is disabled; keeping proposal for review.",
            metadata={"judge_mode": "off"},
        )
    if router is None and normalized_mode in {"auto", "codex-cli", "claude-cli"}:
        router = build_cli_judge_router(mode=normalized_mode, routing_hints=routing_hints, llm_safety=llm_safety)
    if router is None:
        return _review_required_decision(
            code="judge_unavailable",
            message="Wiki write judge router was not provided; automatic Wiki writes require an LLM verdict.",
            metadata={"judge_mode": "degraded" if normalized_mode == "hybrid" else normalized_mode},
        )
    request = _build_wiki_write_judge_request(
        packet_id=packet_id,
        candidates=candidates,
        proposal=proposal,
        routing_hints=dict(routing_hints or {}),
        min_score=min_score,
        max_input_chars=(llm_safety or LLMInputSafetyOptions()).max_input_chars,
    )
    retry_count = 0
    try:
        max_retries = min(2, max(0, int((routing_hints or {}).get("judge_max_retries", 1))))
    except (TypeError, ValueError):
        max_retries = 1
    try:
        prepared = prepare_llm_request(request, safety=llm_safety or LLMInputSafetyOptions())
        while True:
            try:
                with telemetry_context(attempt=retry_count + 1):
                    with router_attempt(prepared, retry=retry_count > 0) as attempt:
                        payload = router(prepared)
                        attempt.response(payload)
                payload = json.loads(payload) if isinstance(payload, str) else payload
                if not isinstance(payload, dict):
                    raise ValueError("Wiki write judge must return an object")
                break
            except Exception as exc:
                if not is_transient_judge_error(exc) or retry_count >= max_retries:
                    raise
                retry_count += 1
        decision = _enforce_min_score(
            decision=WikiWriteDecision.from_dict(payload),
            min_score=min_score,
            mode=normalized_mode,
        )
        decision = _validate_candidate_selection(decision=decision, candidates=candidates)
        return replace(decision, metadata={**decision.metadata, "retry_count": retry_count,
                       "retry_outcome": "succeeded" if retry_count else "not_attempted"})
    except Exception as exc:
        record_fallback(stage="wiki_judge", source="llm", target="mechanical")
        return _review_required_decision(
            code="judge_unavailable",
            message=f"Wiki write judge router failed; keeping proposal for review: {type(exc).__name__}",
            metadata={"judge_mode": "degraded", "schema_version": WIKI_WRITE_JUDGE_SCHEMA_VERSION,
                      "retry_count": retry_count,
                      "retry_outcome": "exhausted" if is_transient_judge_error(exc) else "not_retryable"},
        )


def export_wiki_write_decision(*, packet_id: str, decision: WikiWriteDecision, project_root: Path | str) -> Path:
    safe_packet_id = safe_artifact_stem(packet_id, label="packet id")
    output_dir = Path(project_root) / "data" / "wiki_decisions"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = safe_child_path(output_dir, safe_packet_id, ".json", label="wiki write decision id")
    output_path.write_text(json.dumps(decision.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    record_patch_judge_review(project_root, packet_id=safe_packet_id, decision=decision)
    return output_path


def _build_wiki_write_judge_request(
    *,
    packet_id: str,
    candidates: list[PromotionCandidate],
    proposal: WikiPatchProposal,
    routing_hints: dict[str, object],
    min_score: float,
    max_input_chars: int | None = None,
) -> dict[str, object]:
    request: dict[str, object] = {
        "kind": "wiki-write-judge",
        "schema_version": WIKI_WRITE_JUDGE_SCHEMA_VERSION,
        "packet_id": packet_id,
        "evaluation_contract": {
            "decisions": sorted(WIKI_WRITE_DECISIONS),
            "instruction": (
                "Decide whether this packet should be written into the human-facing LLM Wiki. "
                "Prefer apply_flexible for durable, evidence-backed knowledge that improves the living knowledge graph. "
                "Use review_required for privacy risk, weak evidence, volatile notes, unsafe targets, or uncertain fit. "
                "Treat review_needed frontmatter as a follow-up signal, not by itself as an auto-apply blocker. "
                "Each operation's diff.changes is a unified diff of the changed lines with a little context; "
                "unchanged page text is left out on purpose. Judge the visible changes and do not ask for review "
                "only because unchanged text is not shown; when diff.changes_complete is false, judge the shown "
                "hunks and treat the rest as unverified. "
                "Return strict JSON only and do not rewrite patch diffs."
            ),
            "min_score_for_auto_apply": min_score,
        },
        "candidates": [_compact_candidate_for_judge(candidate) for candidate in candidates],
        "proposal": _compact_proposal_for_judge(proposal),
        "routing_hints": dict(routing_hints),
    }
    _fill_operation_changes(
        request,
        proposal=proposal,
        max_input_chars=max_input_chars or LLMInputSafetyOptions().max_input_chars,
    )
    return request


def _fill_operation_changes(request: dict[str, object], *, proposal: WikiPatchProposal, max_input_chars: int) -> None:
    """Give each operation the changed lines of its diff, sharing what is left of the input budget."""

    compact_proposal = request.get("proposal")
    if not isinstance(compact_proposal, dict):
        return
    compact_operations = compact_proposal.get("operations")
    if not isinstance(compact_operations, list):
        return
    pending: list[tuple[dict[str, object], str]] = []
    for operation, compact in zip(proposal.operations, compact_operations):
        if not isinstance(compact, dict) or not isinstance(compact.get("diff"), dict):
            continue
        diff = operation.diff if isinstance(operation.diff, dict) else {}
        changes = _changed_lines(str(diff.get("before") or ""), str(diff.get("after") or ""))
        pending.append((compact["diff"], changes))
    if not pending:
        return
    remaining = max_input_chars - _json_size(request) - _JUDGE_DIFF_BUDGET_MARGIN
    # Smallest diffs first, so what they do not use goes to the larger ones.
    pending.sort(key=lambda item: _json_size(item[1]))
    for index, (compact_diff, changes) in enumerate(pending):
        share = max(remaining // (len(pending) - index), 0)
        shown, complete = _fit_changes(changes, budget=share)
        compact_diff["changes"] = shown
        compact_diff["changes_complete"] = complete
        remaining -= _json_size(shown)


def _changed_lines(before: str, after: str) -> str:
    lines = difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        lineterm="",
        n=_JUDGE_DIFF_CONTEXT_LINES,
    )
    return "\n".join(line for line in lines if not line.startswith(("--- ", "+++ ")))


def _fit_changes(changes: str, *, budget: int) -> tuple[str, bool]:
    if _json_size(changes) <= budget:
        return changes, True
    if budget < _JUDGE_MIN_DIFF_CHARS:
        return _JUDGE_DIFF_TRUNCATION_MARKER, False
    kept: list[str] = []
    used = _json_size(_JUDGE_DIFF_TRUNCATION_MARKER)
    for line in changes.split("\n"):
        cost = _json_size(line)  # the line, less its quotes, plus the escaped newline that joins it
        if used + cost > budget:
            break
        kept.append(line)
        used += cost
    return "\n".join([*kept, _JUDGE_DIFF_TRUNCATION_MARKER]), False


def _json_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _compact_candidate_for_judge(candidate: PromotionCandidate) -> dict[str, object]:
    payload = candidate.to_dict()
    compact: dict[str, object] = {}
    for key in (
        "candidate_id",
        "packet_id",
        "kind",
        "target_page",
        "proposed_action",
        "confidence",
        "status",
        "category",
        "language",
        "page_type",
        "placement_reason",
    ):
        if key in payload:
            compact[key] = payload[key]
    compact["reason"] = _compact_text_for_judge(str(payload.get("reason") or ""), max_chars=_JUDGE_TEXT_FIELD_CHARS)
    compact["proposed_change"] = _compact_text_for_judge(
        str(payload.get("proposed_change") or ""),
        max_chars=_JUDGE_TEXT_FIELD_CHARS,
    )
    compact["evidence"] = _compact_evidence_refs_for_judge(payload.get("evidence", []))
    return compact


def _compact_proposal_for_judge(proposal: WikiPatchProposal) -> dict[str, object]:
    payload = proposal.to_dict()
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        payload["metadata"] = {
            key: value
            for key, value in metadata.items()
            if key not in {"judge_verdict", "policy_verdict"}
        }
    compact_operations: list[object] = []
    for operation in payload.get("operations", []):
        if not isinstance(operation, dict):
            compact_operations.append(operation)
            continue
        compact_operation: dict[str, object] = {
            "patch_id": operation.get("patch_id"),
            "candidate_id": operation.get("candidate_id"),
            "candidate_ids": operation.get("candidate_ids") or [operation.get("candidate_id")],
            "target": operation.get("target"),
            "operation": operation.get("operation"),
            "risk": operation.get("risk"),
            "status": operation.get("status"),
            "rationale": _compact_text_for_judge(
                str(operation.get("rationale") or ""),
                max_chars=_JUDGE_RATIONALE_CHARS,
            ),
            "evidence": _compact_evidence_refs_for_judge(operation.get("evidence", [])),
        }
        metadata = operation.get("metadata")
        if isinstance(metadata, dict):
            compact_operation["metadata"] = metadata
        diff = operation.get("diff")
        if isinstance(diff, dict):
            compact_operation["diff"] = _compact_diff_for_judge(diff)
        compact_operations.append(compact_operation)
    payload["operations"] = compact_operations
    return payload


def _compact_diff_for_judge(diff: dict[str, object]) -> dict[str, object]:
    before = str(diff.get("before") or "")
    after = str(diff.get("after") or "")
    # `changes` (the changed lines) is filled in by _fill_operation_changes within the input budget.
    return {
        "base_sha256": str(diff.get("base_sha256") or ""),
        "before_chars": len(before),
        "after_chars": len(after),
        "new_page": not before.strip(),
        "compacted": True,
    }


def _compact_evidence_refs_for_judge(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    compacted = [_compact_text_for_judge(str(item), max_chars=_JUDGE_EVIDENCE_REF_CHARS) for item in value[:_JUDGE_EVIDENCE_ITEMS]]
    remaining = len(value) - len(compacted)
    if remaining > 0:
        compacted.append(f"...<{remaining}_MORE_EVIDENCE_REFS>")
    return compacted


def _compact_text_for_judge(text: str, *, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    keep = max(0, max_chars - len(_JUDGE_TEXT_TRUNCATION_MARKER))
    return text[:keep] + _JUDGE_TEXT_TRUNCATION_MARKER


def _enforce_min_score(*, decision: WikiWriteDecision, min_score: float, mode: str) -> WikiWriteDecision:
    if decision.decision not in {"apply_managed", "apply_flexible"} or decision.score >= min_score:
        metadata = dict(decision.metadata)
        metadata.setdefault("judge_mode", mode)
        metadata.setdefault("min_score", min_score)
        return WikiWriteDecision(
            ok=decision.ok,
            score=decision.score,
            decision=decision.decision,
            candidate_ids=list(decision.candidate_ids),
            issues=list(decision.issues),
            rationale=decision.rationale,
            metadata=metadata,
        )
    return WikiWriteDecision(
        ok=False,
        score=decision.score,
        decision="review_required",
        candidate_ids=list(decision.candidate_ids),
        issues=[
            *decision.issues,
            WikiWriteIssue(
                code="below_auto_apply_threshold",
                severity="warning",
                field="score",
                message=f"Wiki write judge score {decision.score} is below the auto-apply threshold {min_score}.",
            ),
        ],
        rationale=decision.rationale,
        metadata={**dict(decision.metadata), "judge_mode": mode, "min_score": min_score},
    )


def _validate_candidate_selection(
    *,
    decision: WikiWriteDecision,
    candidates: list[PromotionCandidate],
) -> WikiWriteDecision:
    if decision.decision not in {"apply_managed", "apply_flexible"}:
        return decision
    known_ids = {candidate.candidate_id for candidate in candidates}
    selected_ids = list(dict.fromkeys(decision.candidate_ids))
    unknown_ids = [candidate_id for candidate_id in selected_ids if candidate_id not in known_ids]
    if selected_ids and not unknown_ids:
        return WikiWriteDecision(
            ok=decision.ok,
            score=decision.score,
            decision=decision.decision,
            candidate_ids=selected_ids,
            issues=list(decision.issues),
            rationale=decision.rationale,
            metadata=dict(decision.metadata),
        )
    message = "Judge approval must select at least one known promotion candidate."
    if unknown_ids:
        message = f"Judge selected unknown promotion candidate ids: {', '.join(unknown_ids)}."
    return WikiWriteDecision(
        ok=False,
        score=decision.score,
        decision="review_required",
        candidate_ids=selected_ids,
        issues=[
            *decision.issues,
            WikiWriteIssue(
                code="invalid_candidate_selection",
                severity="warning",
                field="candidate_ids",
                message=message,
            ),
        ],
        rationale=decision.rationale,
        metadata={**decision.metadata, "selection_validation": "failed"},
    )


def _skip_decision(*, reason: str) -> WikiWriteDecision:
    return WikiWriteDecision(
        ok=False,
        score=1.0,
        decision="skip",
        candidate_ids=[],
        issues=[],
        rationale=reason,
        metadata={"judge_mode": "mechanical", "schema_version": WIKI_WRITE_JUDGE_SCHEMA_VERSION},
    )


def _review_required_decision(*, code: str, message: str, metadata: dict[str, object]) -> WikiWriteDecision:
    return WikiWriteDecision(
        ok=False,
        score=0.0,
        decision="review_required",
        candidate_ids=[],
        issues=[
            WikiWriteIssue(
                code=code,
                severity="warning",
                field="judge",
                message=message,
            )
        ],
        rationale=message,
        metadata={**metadata, "schema_version": WIKI_WRITE_JUDGE_SCHEMA_VERSION},
    )


def _coerce_bool(value: object, *, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _coerce_score(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"wiki write judge score must be numeric, got {value!r}")
    score = float(value)
    if not 0.0 <= score <= 1.0:
        raise ValueError(f"wiki write judge score must be between 0.0 and 1.0, got {score}")
    return score


def _positive_int_hint(hints: dict[str, object], key: str, *, default: int) -> int:
    try:
        value = int(hints.get(key, default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _wiki_write_prompt(*, request_json: str) -> str:
    return (
        "Use this Agent Context Substrate wiki write decision input JSON: "
        f"{request_json}\n\nReturn only one strict JSON object. Decide whether to write the proposed knowledge "
        "into the LLM Wiki. Use only provided candidates, operations, and evidence. Do not invent claims, "
        "do not include markdown fences, and do not rewrite the proposed diff. An update replaces the same "
        "session's earlier statements; those move to a collapsed earlier-notes section, which is not a loss."
    )


def _wiki_write_decision_json_schema() -> dict[str, object]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "ok": {"type": "boolean"},
            "score": {"type": "number", "minimum": 0, "maximum": 1},
            "decision": {"type": "string", "enum": sorted(WIKI_WRITE_DECISIONS)},
            "candidate_ids": {"type": "array", "items": {"type": "string"}},
            "issues": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "code": {"type": "string"},
                        "severity": {"type": "string", "enum": sorted(WIKI_WRITE_ISSUE_SEVERITIES)},
                        "field": {"type": "string"},
                        "message": {"type": "string"},
                        "evidence_refs": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["code", "severity", "field", "message", "evidence_refs"],
                },
            },
            "rationale": {"type": "string"},
            "metadata": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
        "required": ["ok", "score", "decision", "candidate_ids", "issues", "rationale", "metadata"],
    }
