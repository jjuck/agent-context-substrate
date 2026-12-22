from __future__ import annotations

import json
import subprocess

from pathlib import Path
import pytest

from agent_context_substrate.summarizer_backends import LLMInputSafetyOptions, _prepare_llm_request
from agent_context_substrate.promotions import PromotionCandidate
from agent_context_substrate.wiki_patches import plan_wiki_patch_proposal
from agent_context_substrate.wiki_write_judge import (
    CodexCliWikiWriteJudgeRouter,
    WikiWriteDecision,
    evaluate_wiki_write_with_judge,
    export_wiki_write_decision,
    _build_wiki_write_judge_request,
    _wiki_write_decision_json_schema,
)


def _candidate() -> PromotionCandidate:
    return PromotionCandidate(
        candidate_id="packet-1-candidate-1",
        packet_id="packet-1",
        kind="concept_update",
        target_page="summarization",
        reason="Durable claim worth integrating.",
        evidence=["claim:packet-1-claim-1", "message:2"],
        proposed_change="LLM Wiki pages should be maintained as living knowledge graph prose.",
        proposed_action="update_existing",
        confidence=0.91,
        status="pending",
    )


@pytest.mark.parametrize("failure,expected_calls,outcome", [
    (TimeoutError("temporary"), 2, "succeeded"),
    (ValueError("schema invalid"), 1, "not_retryable"),
    (RuntimeError("authentication required"), 1, "not_retryable"),
])
def test_only_transient_judge_failures_retry(tmp_path, failure, expected_calls, outcome):
    candidate = _candidate()
    proposal = plan_wiki_patch_proposal(packet_id="packet-1", candidates=[candidate], wiki_root=tmp_path / "wiki",
                                        write_mode="flexible")
    calls = []

    def router(request):
        calls.append(request)
        if len(calls) == 1:
            raise failure
        return {"ok": False, "score": 0, "decision": "review_required", "candidate_ids": [candidate.candidate_id],
                "issues": [], "rationale": "Human review needed", "metadata": {}}

    result = evaluate_wiki_write_with_judge(packet_id="packet-1", candidates=[candidate], proposal=proposal,
                                           router=router, mode="hybrid")
    assert len(calls) == expected_calls
    assert result.metadata["retry_outcome"] == outcome
    assert result.decision == "review_required"


def test_judge_retry_bound_and_invalid_json_is_not_repaired(tmp_path):
    candidate = _candidate()
    proposal = plan_wiki_patch_proposal(packet_id="packet-1", candidates=[candidate], wiki_root=tmp_path / "wiki",
                                        write_mode="flexible")
    calls = []

    def router(request):
        calls.append(request)
        raise TimeoutError("temporary")

    result = evaluate_wiki_write_with_judge(packet_id="packet-1", candidates=[candidate], proposal=proposal,
                                           router=router, mode="hybrid", routing_hints={"judge_max_retries": 100})
    assert len(calls) == 3
    assert result.metadata["retry_outcome"] == "exhausted"
    calls.clear()

    def malformed(request):
        calls.append(request)
        return "{invalid json"

    result = evaluate_wiki_write_with_judge(packet_id="packet-1", candidates=[candidate], proposal=proposal,
                                           router=malformed, mode="hybrid")
    assert len(calls) == 1
    assert result.metadata["retry_outcome"] == "not_retryable"


def test_export_tracks_judge_review_resolution_and_tolerates_metrics_failure(tmp_path, monkeypatch):
    from agent_context_substrate.wiki_review_metrics import review_report
    review = WikiWriteDecision(False, 0, "review_required", [], [], "Review needed")
    export_wiki_write_decision(packet_id="packet-1", decision=review, project_root=tmp_path)
    assert review_report(tmp_path)["paths"]["patch"]["waiting"] == 1
    passed = WikiWriteDecision(True, 1, "apply_flexible", [], [], "Reviewed")
    export_wiki_write_decision(packet_id="packet-1", decision=passed, project_root=tmp_path)
    assert review_report(tmp_path)["paths"]["patch"]["waiting"] == 0

    def fail(*args, **kwargs):
        raise OSError("read only metrics")

    monkeypatch.setattr("agent_context_substrate.wiki_review_metrics.record_review_event", fail)
    assert export_wiki_write_decision(packet_id="packet-2", decision=review, project_root=tmp_path).is_file()


def test_validation_error_does_not_switch_provider():
    from agent_context_substrate.wiki_write_judge import FallbackJudgeRouter
    calls = []

    def invalid(request):
        raise ValueError("schema rejected")

    with pytest.raises(ValueError, match="schema rejected"):
        FallbackJudgeRouter([invalid, lambda request: calls.append(request)])({})
    assert calls == []


def test_wiki_write_judge_approves_flexible_apply_when_llm_verdict_is_strong(tmp_path) -> None:
    proposal = plan_wiki_patch_proposal(
        packet_id="packet-1",
        candidates=[_candidate()],
        wiki_root=tmp_path / "wiki",
        write_mode="flexible",
    )
    requests: list[dict[str, object]] = []

    def router(request: dict[str, object]) -> dict[str, object]:
        requests.append(request)
        return {
            "ok": True,
            "score": 0.91,
            "decision": "apply_flexible",
            "candidate_ids": ["packet-1-candidate-1"],
            "issues": [],
            "rationale": "Evidence-backed durable knowledge belongs in the LLM Wiki.",
            "metadata": {"model": "judge-test"},
        }

    decision = evaluate_wiki_write_with_judge(
        packet_id="packet-1",
        candidates=[_candidate()],
        proposal=proposal,
        mode="hybrid",
        router=router,
        min_score=0.85,
    )

    assert decision.ok is True
    assert decision.decision == "apply_flexible"
    assert decision.approved_for_auto_apply("apply-flexible") is True
    assert requests[0]["kind"] == "wiki-write-judge"
    assert requests[0]["proposal"]["operations"][0]["operation"] == "create_page"


def test_wiki_write_judge_rejects_approval_with_unknown_candidate_ids(tmp_path: Path) -> None:
    candidate = _candidate()
    proposal = plan_wiki_patch_proposal(
        packet_id="packet-1",
        candidates=[candidate],
        wiki_root=tmp_path / "wiki",
        write_mode="flexible",
    )

    decision = evaluate_wiki_write_with_judge(
        packet_id="packet-1",
        candidates=[candidate],
        proposal=proposal,
        mode="hybrid",
        router=lambda _request: {
            "ok": True,
            "score": 0.95,
            "decision": "apply_flexible",
            "candidate_ids": ["unknown-candidate"],
            "issues": [],
            "rationale": "Approved.",
            "metadata": {},
        },
        min_score=0.85,
    )

    assert decision.ok is False
    assert decision.decision == "review_required"
    assert decision.issues[-1].code == "invalid_candidate_selection"


def test_wiki_write_judge_degrades_to_review_required_without_llm() -> None:
    decision = evaluate_wiki_write_with_judge(
        packet_id="packet-1",
        candidates=[_candidate()],
        proposal=plan_wiki_patch_proposal(packet_id="packet-1", candidates=[_candidate()], wiki_root=Path(".")),
        mode="hybrid",
        router=None,
    )

    assert decision.ok is False
    assert decision.decision == "review_required"
    assert decision.approved_for_auto_apply("apply-flexible") is False
    assert decision.issues[0].code == "judge_unavailable"


def test_codex_cli_wiki_judge_runs_ephemeral_and_ignores_user_config(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("", encoding="utf-8")

    def fake_run(command, **_kwargs):
        calls.append(command)
        payload = {
            "ok": True,
            "score": 0.91,
            "decision": "apply_flexible",
            "candidate_ids": ["packet-1-candidate-1"],
            "issues": [],
            "rationale": "Durable evidence-backed knowledge.",
            "metadata": {},
        }
        stdout = json.dumps(
            {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(payload)}}
        )
        return subprocess.CompletedProcess(args=command, returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr("agent_context_substrate.codex_exec.subprocess.run", fake_run)
    router = CodexCliWikiWriteJudgeRouter(
        codex_command=str(fake_codex),
        project_root=tmp_path,
    )

    result = router({"kind": "wiki-write-judge"})

    assert result["decision"] == "apply_flexible"
    assert "--ephemeral" in calls[0]
    assert "--ignore-user-config" in calls[0]
    assert "--ignore-rules" in calls[0]


def test_export_wiki_write_decision_writes_reviewable_artifact(tmp_path) -> None:
    decision = WikiWriteDecision(
        ok=True,
        score=0.9,
        decision="apply_flexible",
        candidate_ids=["packet-1-candidate-1"],
        issues=[],
        rationale="Approved.",
        metadata={"judge_mode": "hybrid"},
    )

    path = export_wiki_write_decision(packet_id="packet-1", decision=decision, project_root=tmp_path)

    assert path == tmp_path / "data" / "wiki_decisions" / "packet-1.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["decision"] == "apply_flexible"
    assert payload["metadata"]["schema_version"] == "wiki_write_judge_v1"


def test_wiki_write_decision_schema_is_strict_for_codex_structured_output() -> None:
    schema = _wiki_write_decision_json_schema()

    def assert_object_schemas_are_strict(node: object, path: str = "$") -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node.get("additionalProperties") is False, path
            for key, value in node.items():
                assert_object_schemas_are_strict(value, f"{path}.{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                assert_object_schemas_are_strict(value, f"{path}[{index}]")

    assert_object_schemas_are_strict(schema)


def test_wiki_write_decision_normalizes_review_required_ok_flag() -> None:
    decision = WikiWriteDecision.from_dict(
        {
            "ok": True,
            "score": 0.62,
            "decision": "review_required",
            "candidate_ids": ["packet-1-candidate-1"],
            "issues": [
                {
                    "code": "low_confidence",
                    "severity": "warning",
                    "field": "candidates.confidence",
                    "message": "Confidence is below the auto-apply threshold.",
                    "evidence_refs": ["claim:packet-1-claim-1"],
                }
            ],
            "rationale": "Human review should decide whether this belongs in the wiki.",
            "metadata": {},
        }
    )

    assert decision.ok is False
    assert decision.decision == "review_required"
    assert decision.candidate_ids == ["packet-1-candidate-1"]


def test_wiki_write_judge_request_preserves_material_under_default_llm_budget(tmp_path) -> None:
    candidates = [
        PromotionCandidate(
            candidate_id=f"packet-1-candidate-{index}",
            packet_id="packet-1",
            kind="concept_update",
            target_page="Agent Context Substrate",
            reason="Durable claim worth integrating.",
            evidence=[f"claim:packet-1-claim-{index}", "packet:packet-1#micro-1", "message:2"],
            proposed_change=(
                "Agent Context Substrate should preserve enough wiki write judge material "
                "for a real decision. "
                + ("evidence-backed detail " * 24)
            ),
            proposed_action="update_existing",
            confidence=0.91,
            status="pending",
        )
        for index in range(1, 6)
    ]
    proposal = plan_wiki_patch_proposal(
        packet_id="packet-1",
        candidates=candidates,
        wiki_root=tmp_path / "wiki",
        write_mode="flexible",
    )

    request = _build_wiki_write_judge_request(
        packet_id="packet-1",
        candidates=candidates,
        proposal=proposal,
        routing_hints={"codex_timeout_seconds": 90},
        min_score=0.85,
    )
    prepared = _prepare_llm_request(request, safety=LLMInputSafetyOptions())

    assert prepared.get("llm_input_truncated") is not True
    assert len(prepared["candidates"]) == 5
    assert len(prepared["proposal"]["operations"]) == 1
    assert prepared["proposal"]["operations"][0]["candidate_ids"] == [
        f"packet-1-candidate-{index}" for index in range(1, 6)
    ]
    assert prepared["proposal"]["operations"][0]["diff"]["compacted"] is True


def test_wiki_write_judge_request_omits_pre_judge_policy_verdict(tmp_path) -> None:
    proposal = plan_wiki_patch_proposal(
        packet_id="packet-1",
        candidates=[_candidate()],
        wiki_root=tmp_path / "wiki",
        write_mode="flexible",
    )

    request = _build_wiki_write_judge_request(
        packet_id="packet-1",
        candidates=[_candidate()],
        proposal=proposal,
        routing_hints={},
        min_score=0.85,
    )

    metadata = request["proposal"].get("metadata", {})
    assert "policy_verdict" not in metadata
    assert "judge_verdict" not in metadata
    assert "review_needed frontmatter" in request["evaluation_contract"]["instruction"]
    assert "not by itself as an auto-apply blocker" in request["evaluation_contract"]["instruction"]


def test_wiki_write_judge_request_compacts_long_evidence_refs_before_llm_bound(tmp_path) -> None:
    long_source_ref = "hermes-session:packet-1#messages=" + ",".join(str(index) for index in range(1, 750))
    candidates = [
        PromotionCandidate(
            candidate_id=f"packet-1-candidate-{index}",
            packet_id="packet-1",
            kind="wiki_update",
            target_page="context-packet",
            reason="Durable ACS installation/runtime observation worth integrating.",
            evidence=[f"claim:packet-1-claim-{index}", "packet:packet-1#micro-1", long_source_ref],
            proposed_change=(
                "ACS Codex integration should keep wiki write judge candidates and operations visible "
                "even when provenance references are large."
            ),
            proposed_action="update_existing",
            confidence=0.91,
            status="pending",
            category="acs-runtime-observation",
            page_type="knowledge",
        )
        for index in range(1, 5)
    ]
    proposal = plan_wiki_patch_proposal(
        packet_id="packet-1",
        candidates=candidates,
        wiki_root=tmp_path / "wiki",
        write_mode="flexible",
    )

    request = _build_wiki_write_judge_request(
        packet_id="packet-1",
        candidates=candidates,
        proposal=proposal,
        routing_hints={"codex_timeout_seconds": 90},
        min_score=0.85,
    )
    prepared = _prepare_llm_request(request, safety=LLMInputSafetyOptions())

    assert prepared.get("llm_input_truncated") is not True
    assert len(json.dumps(prepared, ensure_ascii=False, sort_keys=True)) <= 12_000
    assert len(prepared["candidates"]) == 4
    assert prepared["proposal"]["operations"][0]["candidate_ids"] == [
        f"packet-1-candidate-{index}" for index in range(1, 5)
    ]
    assert prepared["proposal"]["operations"][0]["target"] == "context-packet.md"


def _page_operation(index: int, before: str, after: str):
    from agent_context_substrate.wiki_patches import WikiPatchOperation

    return WikiPatchOperation(
        patch_id=f"patch-{index}",
        candidate_id="packet-1-candidate-1",
        target=f"concepts/page-{index}.md",
        operation="replace_page",
        rationale="Integrate the claim.",
        evidence=["claim:packet-1-claim-1"],
        risk="medium",
        diff={"before": before, "after": after, "base_sha256": "x"},
        status="proposed",
    )


def test_wiki_write_judge_request_shows_changed_lines_not_excerpts() -> None:
    from agent_context_substrate.wiki_patches import WikiPatchProposal

    unchanged = "\n".join(f"Existing knowledge line {line} stays as it is." for line in range(200))
    before = unchanged + "\nOld claim about summaries."
    after = unchanged + "\nLLM Wiki pages should be maintained as living knowledge graph prose."
    proposal = WikiPatchProposal(
        proposal_id="proposal-1",
        packet_id="packet-1",
        operations=[_page_operation(1, before, after)],
        status="proposed",
    )

    request = _build_wiki_write_judge_request(
        packet_id="packet-1",
        candidates=[_candidate()],
        proposal=proposal,
        routing_hints={},
        min_score=0.85,
    )
    prepared = _prepare_llm_request(request, safety=LLMInputSafetyOptions())
    diff = prepared["proposal"]["operations"][0]["diff"]

    assert prepared.get("llm_input_truncated") is not True
    assert diff["changes_complete"] is True
    assert "-Old claim about summaries." in diff["changes"]
    assert "+LLM Wiki pages should be maintained as living knowledge graph prose." in diff["changes"]
    # Unchanged text beyond the context lines is left out on purpose.
    assert "Existing knowledge line 10 stays" not in diff["changes"]
    assert diff["before_chars"] == len(before)
    assert "unchanged page text is left out" in prepared["evaluation_contract"]["instruction"]


def test_wiki_write_judge_request_splits_the_budget_and_marks_partial_changes() -> None:
    from agent_context_substrate.wiki_patches import WikiPatchProposal

    small = _page_operation(1, "", "# Small page\nOne new line.")
    large = _page_operation(2, "", "\n".join(f"New paragraph {line} " + "detail " * 30 for line in range(400)))
    proposal = WikiPatchProposal(
        proposal_id="proposal-1",
        packet_id="packet-1",
        operations=[large, small],
        status="proposed",
    )

    request = _build_wiki_write_judge_request(
        packet_id="packet-1",
        candidates=[_candidate()],
        proposal=proposal,
        routing_hints={},
        min_score=0.85,
        max_input_chars=12_000,
    )
    prepared = _prepare_llm_request(request, safety=LLMInputSafetyOptions(max_input_chars=12_000))
    diffs = {operation["patch_id"]: operation["diff"] for operation in prepared["proposal"]["operations"]}

    assert prepared.get("llm_input_truncated") is not True
    assert len(json.dumps(prepared, ensure_ascii=False)) <= 12_000
    assert diffs["patch-1"]["changes_complete"] is True and diffs["patch-1"]["new_page"] is True
    assert "+One new line." in diffs["patch-1"]["changes"]
    assert diffs["patch-2"]["changes_complete"] is False
    assert diffs["patch-2"]["changes"].endswith("<MORE_CHANGED_LINES_OMITTED>")
    assert len(diffs["patch-2"]["changes"]) > 5_000
