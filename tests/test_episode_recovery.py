import json
from datetime import datetime, timezone

import pytest

from agent_context_substrate import episode_recovery as er
from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.cli import main
from agent_context_substrate.ledger import SessionLedger
from agent_context_substrate.memory_pointers import import_memory
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.recovery import build_recovery_brief
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.session_start import _load_brief


def bundle(*rows):
    return {
        "session": {"id": "test", "source": "codex", "cwd": "/workspace/example"},
        "messages": [{"id": 2 * i + 1, "role": role, "content": text} for i, (role, text) in enumerate(rows)],
    }


def episode(tmp_path, *rows):
    return er.build_episodes(HarnessPaths(project_root=tmp_path), bundle(*rows))


def items(e, kind):
    return [i["text"] for i in e["summary"]["items"] if i["kind"] == kind]


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def seed(root, raw):
    from agent_context_substrate.finalize_artifacts import build_finalize_artifacts, FinalizeArtifactOptions
    from agent_context_substrate.session_bundle import SessionBundle

    paths = HarnessPaths(project_root=root)
    source = paths.exports_dir / "raw/codex/test.json"
    write(source, raw)
    result = build_finalize_artifacts(
        session_bundle=SessionBundle.from_raw_bundle(raw),
        raw_export_path=source,
        paths=paths,
        options=FinalizeArtifactOptions(
            session_id="test", packet_id="test", task_title="Test", macro_context="Example"
        ),
    )
    SessionLedger(paths.index_dir / "session_ledger.json").mark_completed(
        session_id="test",
        pipeline="session_finalize",
        artifact_paths={"raw_export_path": str(source), "packet_json_path": str(result.packet_json_path)},
        issue_count=0,
    )
    return build_recovery_brief("test", project_root=root, wiki_root=root / "wiki", episodes=False)


def test_long_conversation_middle_and_last_correction(tmp_path):
    p = episode(
        tmp_path,
        ("user", "First request"),
        ("assistant", "x" * 26000),
        ("user", "New task: transport"),
        ("assistant", "We chose SQLite because one writer is sufficient."),
        ("user", "New task: limits"),
        ("assistant", "Decision: use 10"),
        ("user", "Correction: use 25"),
        ("assistant", "Implemented the change."),
    )
    assert len(p["episodes"]) == 4
    assert items(p["episodes"][1], "reason") and items(p["episodes"][1], "decision")
    assert p["episodes"][2]["superseded"] and "use 10" not in json.dumps(p)
    assert "use 25" in items(p["episodes"][-1], "decision")[0]
    assert p["episodes"][1]["pointer"] == "codex-thread:test#messages=5,7"


@pytest.mark.parametrize(
    "output,report,state",
    [
        ("2 passed", "Implemented and verified.", "completed"),
        ("2 passed", "I will implement the change.", "active"),
        ("2 passed", "Not fixed yet.", "active"),
        ("2 passed", "Implemented. Deployment pending.", "active"),
        ("2 passed", "설정을 반영했습니다.", "completed"),
        ("2 passed", "설정을 수정했습니다.\n서비스에는 반영이 안 됐습니다.", "active"),
        ("2 passed", "설정을 수정했습니다.\n서비스에서는 재현되지 않습니다.", "active"),
        ("2 passed", "설정을 수정했습니다.\n운영 환경 검증이 필요합니다.", "active"),
        ("2 passed", "설정을 수정했습니다.\n설치 패키지를 다시 만들어야 합니다.", "active"),
        ("2 passed", "설정을 수정했습니다.\n설치 테스트는 진행 불가입니다.", "blocked"),
        ("========== 2 passed, 1 skipped, 1 warning in 0.09s ==========", "Completed.", "completed"),
        ("Output:\r\n2 passed in 1.30s\r\n", "Completed.", "completed"),
        ("1 failed, 2 passed", "Completed.", "blocked"),
        ("README suggests recording 2 passed after the checks.", "Completed.", "active"),
        ("function_call name=echo arguments=2 passed", "Completed.", "active"),
        ("exit code 0", "Completed.", "active"),
    ],
)
def test_proposal_report_and_tool_are_distinct(tmp_path, output, report, state):
    p = episode(tmp_path, ("user", "Implement it"), ("tool", output), ("assistant", report))
    assert p["state"] == state
    if state == "completed":
        assert p["state_evidence"] == [3, 5]
    if state == "blocked":
        assert items(p["episodes"][0], "failure") or items(p["episodes"][0], "unverified")


def test_reports_each_concrete_step_without_claiming_overall_completion(tmp_path):
    steps = ["실제 앱의 Codex 훅 Stop 수집에 성공했습니다.", "큐 등록과 복구 파일 생성까지 확인했습니다."]
    raw = bundle(("user", "Codex 훅 오류를 실제 앱에서 검증해줘."), ("assistant", " ".join(steps)))
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)

    assert brief.progress == steps and brief.episode_recovery["state"] == "active"
    assert not brief.risk_notes and not brief.next_actions
    result_items = [item for item in brief.episode_recovery["episodes"][-1]["summary"]["items"]
                    if item["kind"] == "result"]
    assert [(item["text"], item["message_ids"], item["basis"]) for item in result_items] == [
        (step, [3], "assistant") for step in steps
    ]


def test_local_step_success_preserves_the_outstanding_live_check(tmp_path):
    raw = bundle(
        ("user", "지난번 Codex 훅 오류를 수정하고 검증해줘."),
        ("assistant", "Codex 훅 오류는 55fa2a1 커밋에서 수정했습니다. 임시 큐 등록은 성공했습니다. "
         "실제 앱 Stop 수집은 아직 미확인입니다. 다음 작업은 실제 앱에서 Stop 수집을 확인하는 것입니다."),
    )
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)

    assert brief.progress == ["Codex 훅 오류는 55fa2a1 커밋에서 수정했습니다.", "임시 큐 등록은 성공했습니다."]
    assert brief.episode_recovery["state"] == "active"
    assert brief.risk_notes == ["실제 앱 Stop 수집은 아직 미확인입니다."]
    assert brief.next_actions == ["실제 앱에서 Stop 수집을 확인하는 것입니다."]


def test_passing_checks_and_a_step_report_do_not_promote_completion(tmp_path):
    p = episode(tmp_path, ("user", "Validate the live app export."), ("tool", "3 passed in 0.50s"),
                ("assistant", "The sandbox export succeeded. I confirmed the sample file exists."))
    assert (p["state"], p["state_evidence"]) == ("active", [3])
    assert items(p["episodes"][-1], "result") == ["The sandbox export succeeded.", "I confirmed the sample file exists."]
    assert items(p["episodes"][-1], "verified") == ["Tool reported passing checks"]


def test_examples_and_provisional_reports_do_not_become_observed_progress(tmp_path):
    p = episode(tmp_path, ("user", "Validate live app export."),
                ("assistant", "Expected result: The live app export succeeded. "
                 "I confirmed the export is pending.\n\n## Example\nThe live app export succeeded.\n"))
    assert p["state"] == "active"
    assert not items(p["episodes"][-1], "result")


def test_confirming_a_step_failed_retains_the_risk(tmp_path):
    report = "운영 앱 내보내기가 실패한 것을 확인했습니다."
    p = episode(tmp_path, ("user", "운영 앱 내보내기를 검증해줘."), ("tool", "3 passed in 0.50s"),
                ("assistant", report))
    assert (p["state"], p["state_evidence"]) == ("active", [5])
    assert items(p["episodes"][-1], "unverified") == [report]
    assert not items(p["episodes"][-1], "result")


@pytest.mark.parametrize("report", [
    "업로드가 실패한 것이 아닙니다.",
    "업로드가 실패했지만 이제는 정상 동작합니다.",
    "The export had failed but now works.",
    "The export did not fail.",
])
def test_denied_or_resolved_failure_is_not_a_current_risk_or_completion(tmp_path, report):
    p = episode(tmp_path, ("user", "Validate the export."), ("tool", "3 passed in 0.50s"), ("assistant", report))
    assert (p["state"], p["state_evidence"]) == ("active", [3])
    assert not items(p["episodes"][-1], "unverified")
    assert not items(p["episodes"][-1], "result")


def test_failure_denial_does_not_cover_an_independent_unverified_step(tmp_path):
    report = "Deployment is still unverified, but the export has not failed."
    p = episode(tmp_path, ("user", "Validate the export and deploy it."), ("assistant", report))
    assert items(p["episodes"][-1], "unverified") == [report]


def test_answered_questions_and_stopped_work(tmp_path):
    p = episode(
        tmp_path,
        ("user", "What did we decide?"),
        ("assistant", "We chose file storage."),
        ("user", "Stop here"),
        ("assistant", "Next: retry later"),
    )
    assert not items(p["episodes"][0], "question")
    assert p["state"] == "blocked"
    assert items(p["episodes"][-1], "next") == ["retry later"]
    assert episode(tmp_path, ("user", "What next?"))["episodes"][0]["summary"]["items"][-1]["kind"] == "question"
    assert episode(tmp_path, ("assistant", "I suggest a retry."))["state"] == "unknown"


def test_confirmation_is_evidence_and_later_unresolved_work_stays_open(tmp_path):
    user = ("user", "정상 동작 확인했습니다.")
    p = episode(tmp_path, user, ("tool", "2 passed"))
    assert (p["state"], p["state_evidence"]) == ("completed", [1])

    p = episode(tmp_path, user, ("assistant", "운영 환경 검증이 필요합니다."))
    assert (p["state"], p["state_evidence"]) == ("active", [3])
    assert items(p["episodes"][-1], "unverified") == ["운영 환경 검증이 필요합니다."]
    assert not items(p["episodes"][-1], "next")

    p = episode(tmp_path, ("user", "작업 완료 확인해 주세요."))
    assert p["state"] == "active"


def test_interruption_survives_a_late_passing_tool(tmp_path):
    p = episode(tmp_path, ("user", "여기까지"), ("tool", "2 passed"))
    assert (p["state"], p["state_evidence"]) == ("blocked", [1])


def test_correction_carries_only_the_explicitly_retained_decision(tmp_path):
    p = episode(
        tmp_path,
        ("user", "Prepare the workshop badges. Keep the typeface humanist. Use green ink."),
        ("assistant", "Next: buy green ink."),
        ("user", "Correction: use violet ink. Leave the typeface as before."),
        ("assistant", "The proof is still outstanding. Next step is to send the new proof."),
    )
    old, current = p["episodes"]
    assert old["superseded"] and not old["summary"]["items"]
    assert items(current, "decision") == ["Correction: use violet ink."]
    assert items(current, "next") == ["send the new proof."]
    assert p["decisions"] == [
        {"text": "Keep the typeface humanist.", "message_ids": [1], "episodes": [old["id"]]}
    ]


def test_ambiguous_retention_does_not_restore_superseded_decisions(tmp_path):
    p = episode(
        tmp_path,
        ("user", "Use oval labels for the front. Use square labels for the back."),
        ("assistant", "Both layouts are ready."),
        ("user", "Correction: use circles. Leave the labels unchanged."),
    )
    assert not p["decisions"]
    assert p["episodes"][0]["superseded"]


def test_future_action_does_not_clear_a_prior_blocker(tmp_path):
    turns = (
        ("user", "Replace the visitor guide. Use blue lettering."),
        ("assistant", "We are waiting for access to the publishing system."),
        ("user", "Next action: ask the publisher for access."),
    )
    blocked = episode(tmp_path, *turns)
    assert (blocked["state"], blocked["state_evidence"]) == ("blocked", [3])
    assert items(blocked["episodes"][-1], "next") == ["ask the publisher for access."]

    active = episode(tmp_path, *turns, ("assistant", "Access has been granted. Next: upload the guide."))
    assert (active["state"], active["state_evidence"]) == ("active", [7])


def test_hypothetical_completion_and_test_scope_do_not_complete_work(tmp_path):
    p = episode(tmp_path, ("user", "점검이 통과하면 이 작업은 완료로 처리해 주세요."))
    assert p["state"] == "active"
    p = episode(tmp_path, ("user", "이 작업은 완료됐는지 확인해 주세요."))
    assert p["state"] == "active"

    p = episode(
        tmp_path,
        ("user", "Replace the public download."),
        ("tool", "3 passed in 0.25s"),
        ("assistant", "The archive was rebuilt. I only verified the local copy."),
    )
    assert (p["state"], p["state_evidence"]) == ("active", [5])
    assert not items(p["episodes"][-1], "next")


@pytest.mark.parametrize(
    "message,requested_work",
    [
        ("작업을 완료했습니다. 새로운 기능을 구현해 주세요.", "새로운 기능을 구현해 주세요."),
        ("새로운 기능을 구현해 주세요. 작업을 완료했습니다.", "새로운 기능을 구현해 주세요."),
        ("The task is complete. Please run the migration now.", "Please run the migration now."),
        ("Fix another issue. The task is complete.", "Fix another issue."),
    ],
)
def test_completion_for_one_task_does_not_complete_another(tmp_path, message, requested_work):
    p = episode(tmp_path, ("user", message))
    assert (p["state"], p["state_evidence"]) == ("active", [1])
    assert items(p["episodes"][-1], "request") == [requested_work]
    assert not items(p["episodes"][-1], "next")


@pytest.mark.parametrize("message", ["The previous task is complete.", "어제 요청한 변경은 끝났습니다."])
def test_historical_confirmation_does_not_establish_current_state(tmp_path, message):
    p = episode(tmp_path, ("user", message))
    assert (p["state"], p["state_evidence"]) == ("unknown", [])


@pytest.mark.parametrize("message", [
    "The task is complete. Thanks for the help.",
    "작업을 완료했습니다. 운영 기록도 제대로 남아서 확인할 수 있었습니다.",
])
def test_completion_accepts_thanks_and_supporting_context(tmp_path, message):
    p = episode(tmp_path, ("user", message))
    assert (p["state"], p["state_evidence"]) == ("completed", [1])


def test_conditional_instruction_retains_constraint_without_promoting_a_hypothesis(tmp_path):
    p = episode(tmp_path, ("user", "If evaluation succeeds, we should use the new API. "
                          "Set the archive to write only if approved. If approved, keep the new audit format."))
    assert items(p["episodes"][-1], "decision") == [
        "Set the archive to write only if approved.", "If approved, keep the new audit format."
    ]


def test_examples_and_options_do_not_reopen_completed_work(tmp_path):
    p = episode(
        tmp_path,
        ("user", "Update the catalog."),
        ("user", "The catalog matches the requested change. Please close this task as complete. Next: none."),
        ("assistant", "**Examples**\nNext: run a sample catalog publish.\n\n"
         "**Additional notes**\nNext: optionally test a second catalog.\n"
         "> Next: replace the example data."),
    )
    assert (p["state"], p["state_evidence"]) == ("completed", [3])
    assert not items(p["episodes"][-1], "next")


def test_reference_question_does_not_infer_work_or_decisions(tmp_path):
    p = episode(
        tmp_path,
        ("user", "Would transparent labels be easier to read? I haven't asked anyone to change them."),
        ("tool", "3 passed in 0.09s"),
        ("assistant", "For example: use a dark border. It could improve readability."),
    )
    assert (p["state"], p["state_evidence"]) == ("unknown", [])
    assert not items(p["episodes"][-1], "decision")
    assert not items(p["episodes"][-1], "next")


def test_embedded_correction_keeps_a_current_explicit_restatement(tmp_path):
    p = episode(
        tmp_path,
        ("user", "Position the clock above the center mark. Keep the dial visible."),
        ("assistant", "Next: assemble the top mount."),
        ("user", "I misread the drawing. Correction: position the clock below the mark. The dial stays visible."),
    )
    assert p["episodes"][0]["superseded"]
    assert items(p["episodes"][-1], "decision") == [
        "Correction: position the clock below the mark.", "The dial stays visible."
    ]


def test_user_placement_and_measurement_directives_are_decisions(tmp_path):
    p = episode(tmp_path, ("user", "Count deliveries by shift. The panel must put the export icon above the footer."))
    assert items(p["episodes"][-1], "decision") == [
        "Count deliveries by shift.", "The panel must put the export icon above the footer."
    ]


def test_configured_scope_preserves_rule_and_rejects_simulated_completion(tmp_path):
    p = episode(
        tmp_path,
        ("user", "현장 단말의 화면을 변경해 주세요. 경고 알림은 상단으로 고정해 주세요."),
        ("tool", "4 passed in 0.30s"),
        ("assistant", "시뮬레이션에서는 통과했습니다. 현장 단말에 적용된 건 아닙니다."),
        ("user", "그러면 다음 단계는 현장 단말 화면 확인으로 잡아 주세요."),
    )
    preliminary, current = p["episodes"]
    assert preliminary["summary"]["state"] == "active"
    assert preliminary["summary"]["state_evidence"] == [5]
    assert items(preliminary, "decision") == ["경고 알림은 상단으로 고정해 주세요."]
    assert items(current, "next") == ["현장 단말 화면 확인으로 잡아 주세요."]


def test_dependency_handoff_lists_remain_blocked_until_work_resumes(tmp_path):
    p = episode(
        tmp_path,
        ("user", "Start the print run."),
        ("assistant", "I need the supervisor's authorization before starting the press."),
        ("user", "Please pause here. When the operator returns, verify the signed authorization."),
        ("assistant", "### Pending checks\n\n- Verify the startup interlock\n- Skip this if desired"),
    )
    assert (p["state"], p["state_evidence"]) == ("blocked", [5])
    assert items(p["episodes"][-1], "next") == [
        "When the operator returns, verify the signed authorization.", "Verify the startup interlock"
    ]


def test_quoted_checklists_and_uncommitted_options_do_not_create_work(tmp_path):
    p = episode(
        tmp_path,
        ("user", "The scanner update is finished."),
        ("assistant", "````markdown\n```sample\nExample output\n```\nNext: reverse the feed direction.\n````\n"
         "Pending: we might audit another scanner. If we are blocked, perhaps open a ticket."),
    )
    assert (p["state"], p["state_evidence"]) == ("completed", [1])
    assert not items(p["episodes"][-1], "next")


@pytest.mark.parametrize("message,expected", [
    ("백업 목록을 TSV로 저장해 주세요. 오래된 항목은 계속 지원해야 합니다.",
     ["백업 목록을 TSV로 저장해 주세요.", "오래된 항목은 계속 지원해야 합니다."]),
    ("내부 큐로만 받고, 중복 항목은 집계에서 빼 줘. 자동 재시도는 끄기로 하죠.",
     ["내부 큐로만 받고, 중복 항목은 집계에서 빼 줘.", "자동 재시도는 끄기로 하죠."]),
    ("프로덕션 입력은 외부로 보내지 마세요.", ["프로덕션 입력은 외부로 보내지 마세요."]),
    ("Let's go with per-tenant queues. Please don't publish the traces. Store the index in memory.",
     ["Let's go with per-tenant queues.", "Please don't publish the traces.", "Store the index in memory."]),
    ("We'll target Node 24 for the workers.", ["We'll target Node 24 for the workers."]),
])
def test_ordinary_software_calls_keep_selected_values_and_prohibitions(tmp_path, message, expected):
    p = episode(tmp_path, ("user", message))
    assert items(p["episodes"][-1], "decision") == expected


@pytest.mark.parametrize("message,expected", [
    ("일단 작업을 멈추고 권한을 받은 뒤에 배포해 줘.", ["권한을 받은 뒤에 배포해 줘."]),
    ("잠시 기다려 주세요. 사용하는 키가 없습니다.", []),
    ("아직 허가 전입니다. 우선 새 묶음의 구문을 점검해 주세요.", ["우선 새 묶음의 구문을 점검해 주세요."]),
    ("승인 대기 중입니다. 승인이 나면 스테이징 점검을 다시 실행합니다.",
     ["승인이 나면 스테이징 점검을 다시 실행합니다."]),
])
def test_blocked_work_can_include_explicit_resumption(tmp_path, message, expected):
    p = episode(tmp_path, ("user", message))
    assert (p["state"], p["state_evidence"]) == ("blocked", [1])
    assert items(p["episodes"][-1], "next") == expected


def test_concrete_future_assignment_and_dependency_in_one_assistant_reply(tmp_path):
    p = episode(
        tmp_path, ("user", "Enable the invoice job."),
        ("assistant", "We are blocked until the certificate arrives, then rerun the preflight. "
         "I'll compare the new issuer to the approved fingerprint."),
    )
    assert (p["state"], p["state_evidence"]) == ("blocked", [3])
    assert items(p["episodes"][-1], "next") == [
        "We are blocked until the certificate arrives, then rerun the preflight.",
        "I'll compare the new issuer to the approved fingerprint.",
    ]


def test_asking_about_settings_or_possible_followup_does_not_assign_work(tmp_path):
    p = episode(tmp_path, ("user", "버전을 v3로 유지하면 어떨까요? 잠시 기다려야 하나요?"),
                ("assistant", "Perhaps we'll rerun the suite someday. 다음에는 다시 실행하지 않겠습니다."))
    assert p["state"] == "unknown"
    assert not items(p["episodes"][-1], "decision")
    assert not items(p["episodes"][-1], "next")


def test_terminal_progress_can_commit_to_work_without_acting_as_completion_evidence(tmp_path):
    raw = bundle(
        ("user", "Repair the badge scanner startup."),
        ("tool", "1 failed in 0.09s"),
        ("assistant", "I fixed the setup fixture. Next I need to rerun the badge scanner test."),
    )
    raw["messages"][2]["phase"] = "commentary"
    paths = HarnessPaths(project_root=tmp_path)
    progress = er.build_episodes(paths, raw)
    assert (progress["state"], progress["state_evidence"]) == ("active", [5])
    assert items(progress["episodes"][-1], "next") == ["rerun the badge scanner test."]
    assert not items(progress["episodes"][-1], "result")

    raw["messages"].append({"id": 7, "role": "tool", "content": "3 passed in 0.09s"})
    after_run = er.build_episodes(paths, raw)
    assert (after_run["state"], after_run["state_evidence"]) == ("active", [7])
    assert not items(after_run["episodes"][-1], "next")


@pytest.mark.parametrize("ack", ["Okay, thanks.", "알겠습니다. 감사합니다."])
@pytest.mark.parametrize("phase", ["commentary", "final_answer"])
def test_acknowledgment_preserves_current_task_and_follow_up(tmp_path, ack, phase):
    title = "Fix the queue deadline calculation."
    raw = bundle(("user", title), ("assistant", "Next: verify deadlines across a leap day."), ("user", ack))
    raw["messages"][1]["phase"] = phase
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)

    assert brief.task_title == title
    assert brief.next_actions == ["verify deadlines across a leap day."]
    assert brief.episode_recovery["state_evidence"] == [3]
    assert brief.episode_recovery["episodes"][-1]["message_ids"] == [1, 3, 5]


@pytest.mark.parametrize("steering", [
    "No.", "아니요.", "Thanks. I approve the checklist. Continue publishing.",
    "감사합니다. 더 진행하지 말고 중단해 주세요.", "Thanks. New task: verify the import instead.",
])
def test_steering_is_distinct_from_acknowledging_old_work(tmp_path, steering):
    raw = bundle(("user", "Replace the export fixture."), ("assistant", "Next: run the old fixture."), ("user", steering))
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)

    assert brief.episode_recovery["episodes"][-1]["message_ids"] == [5]
    assert brief.episode_recovery["state_evidence"] == [5]
    assert not brief.next_actions


@pytest.mark.parametrize("ending", ["Thanks.", "감사합니다. 완료 확인했습니다."])
def test_closure_evidence_with_acknowledgment(tmp_path, ending):
    p = episode(tmp_path, ("user", "Publish the scanner change."),
                ("assistant", "Please verify the changed feed direction on the actual scanner."),
                ("user", "This task is complete."), ("user", ending))
    expected_confirmation = 5 if ending == "Thanks." else 7
    assert (p["state"], p["state_evidence"]) == ("completed", [expected_confirmation])


@pytest.mark.parametrize("earlier,later", [
    ("Set the spooler retry limit to 4.", "Set the spooler retry limit to 1."),
    ("스풀러 재시도 한도를 4회로 설정해 주세요.", "스풀러 재시도 한도는 1회로 설정하세요."),
    ("For staging, set the cache timeout to 40 ms.", "Set the cache timeout to 20ms in staging."),
    ("Set the diagnostic output mode to compact.", "Set the diagnostic output mode to verbose."),
    ("Set `retry_limit` to `4`.", "Set `retry_limit` to `1`."),
])
@pytest.mark.parametrize("assistant_reply", [False, True])
def test_current_brief_keeps_only_latest_setting_with_old_evidence_intact(tmp_path, earlier, later, assistant_reply):
    rows = [("user", earlier)]
    if assistant_reply:
        rows.append(("assistant", "I configured the chosen value."))
    rows.append(("user", later))
    raw = bundle(*rows)
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)

    assert brief.decisions == [later]
    assert brief.task_title == later
    assert brief.episode_recovery["current_task"]["message_ids"] == [raw["messages"][-1]["id"]]
    original = brief.episode_recovery["episodes"][0]
    assert not original["superseded"]
    assert original["pointer"].startswith("codex-thread:test#messages=1")
    assert any(item["text"] == earlier and item["message_ids"] == [1] for item in original["summary"]["items"])


@pytest.mark.parametrize("earlier,applied,later,response,success", [
    ("Set the worker retry limit to 4.", "The worker retry limit was set to 4.",
     "Set the worker retry limit to 1.", "The worker retry limit was set to 1.", True),
    ("Set the worker retry limit to 4.", "The worker retry limit was set to 4.",
     "Set the worker retry limit to 1.", "The worker retry limit was set to 1. The update failed.", False),
    ("Set the worker retry limit to 4.", "The worker retry limit was set to 4.",
     "Set the worker retry limit to 1.", "I could not set the worker retry limit to 1.", False),
    ("작업자 재시도 한도를 4회로 설정해 주세요.", "작업자 재시도 한도를 4회로 설정했습니다.",
     "작업자 재시도 한도를 1회로 설정해 주세요.", "작업자 재시도 한도를 1회로 설정하지 못했습니다.", False),
    ("작업자 재시도 한도를 4회로 설정해 주세요.", "작업자 재시도 한도를 4회로 설정했습니다.",
     "작업자 재시도 한도를 1회로 설정해 주세요.", "작업자 재시도 한도를 1회로 설정했습니다.", True),
])
def test_latest_setting_goal_can_differ_from_last_reported_value(tmp_path, earlier, applied, later, response, success):
    raw = bundle(("user", earlier), ("assistant", applied), ("user", later), ("assistant", response))
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)
    assert brief.decisions == [later]
    assert brief.progress == [response if success else applied]
    assert brief.risk_notes == ([] if success else [response])
    assert brief.episode_recovery["state"] != "completed"
    first, second = brief.episode_recovery["episodes"]
    for group, row in ((first, raw["messages"][1]), (second, raw["messages"][3])):
        assert any(item["text"] == row["content"] and item["message_ids"] == [row["id"]]
                   for item in group["summary"]["items"])


@pytest.mark.parametrize("earlier,later", [
    ("For staging, set the cache timeout to 40 ms.", "For production, set the cache timeout to 20 ms."),
    ("스테이징의 캐시 대기 시간을 4초로 설정해 주세요.", "운영 환경의 캐시 대기 시간을 1초로 설정해 주세요."),
    ("Set the upload worker timeout to 40 ms.", "Set the download worker timeout to 20 ms."),
    ("Set the cache timeout to 40 ms.", "Set the cache timeout to 20 seconds."),
    ("Set the cache timeout to 40 ms.", "Set the cache timeout to 20 ms only during the soak test."),
    ("Set the cache timeout to 40 ms.", "Set the cache timeout to 20 ms for five minutes."),
    ("Set the cache timeout to 40 ms.", "If the load increases, set the cache timeout to 20 ms."),
    ("Set the cache timeout to 40 ms.", "Do not set the cache timeout to 20 ms."),
    ("Set the cache timeout to 40 ms.", "The cache timeout must stay at 20 ms while the hotfix runs."),
])
def test_independent_or_conditional_settings_remain_visible_together(tmp_path, earlier, later):
    raw = bundle(("user", earlier), ("assistant", "The initial value is configured."), ("user", later))
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)
    assert earlier in brief.decisions and later in brief.decisions


@pytest.mark.parametrize("intermediate", [
    ("user", "Check the production host before continuing."),
    ("assistant", "I switched from staging to production."),
    ("assistant", "I configured the earlier value in staging."),
    ("assistant", "We are blocked until deployment is approved."),
])
def test_changed_or_uncertain_context_does_not_replace_a_setting(tmp_path, intermediate):
    earlier = "Set the cache timeout to 40 ms."
    later = "Set the cache timeout to 20 ms."
    raw = bundle(("user", earlier), intermediate, ("user", later))
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)
    assert earlier in brief.decisions and later in brief.decisions


@pytest.mark.parametrize("later", [
    "Last week we set the cache timeout to 20 ms.", "지난주 시험에서 캐시 대기 시간을 20ms로 설정했었어요.",
    "We should consider setting the cache timeout to 20 ms.", "Should we set the cache timeout to 20 ms?",
    "Our cache timeout measurement was 20 ms.", "We plan to set the cache timeout to 20 ms after review.",
])
def test_observations_history_and_proposals_do_not_replace_current_settings(tmp_path, later):
    earlier = "Set the cache timeout to 40 ms."
    raw = bundle(("user", earlier), ("assistant", "The current value is configured."), ("user", later))
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)
    assert brief.decisions == [earlier]


def test_standalone_assignment_parser_can_opt_in_to_support_reports():
    from agent_context_substrate.setting_revisions import parse_setting_assignment

    before = parse_setting_assignment("Set the relay timeout to 40 ms in staging.")
    after = parse_setting_assignment("The relay timeout was set to 20 ms in staging.", allow_report=True)
    assert before is not None and after is not None and after.supersedes(before)
    assert parse_setting_assignment("The relay timeout was set to 20 ms in staging.") is None
    assert parse_setting_assignment("The measured relay latency was 20 ms in staging.", allow_report=True) is None
    assert parse_setting_assignment("The relay timeout was set to 20 ms for five minutes.", allow_report=True) is None
    assert parse_setting_assignment("시험에서 릴레이 대기 시간을 20ms로 설정했습니다.", allow_report=True) is not None


@pytest.mark.parametrize("report", [
    "The relay timeout was not set to 20 ms.",
    "The relay timeout was set to 20 ms in staging but failed.",
    "The relay timeout was set to 20 ms in staging but rolled back.",
    "We expected the relay timeout was set to 20 ms.",
    "It seems the relay timeout was set to 20 ms.",
    "릴레이 대기 시간을 20ms로 설정하려 했습니다.",
    "릴레이 대기 시간을 20ms로 설정했습니다가 원복했습니다.",
])
def test_unconfirmed_assignment_reports_cannot_replace_a_setting(report):
    from agent_context_substrate.setting_revisions import parse_setting_assignment

    assert parse_setting_assignment(report, allow_report=True) is None


def test_external_block_and_next_evidence_survive_a_bare_hold_and_an_aside(tmp_path):
    p = episode(
        tmp_path,
        ("user", "Replace the graphic in the service guide."),
        ("assistant", "We are blocked until the copyright owner responds. The handoff is to obtain written permission."),
        ("user", "Agreed. Hold the change until the owner responds."),
        ("user", "The print edition was raised in a separate ticket. No effect on this guide."),
    )
    assert (p["state"], p["state_evidence"]) == ("blocked", [3, 5])
    pending = [item for item in p["episodes"][-1]["summary"]["items"] if item["kind"] == "next"]
    assert [(item["text"], item["message_ids"]) for item in pending] == [("obtain written permission.", [3])]


def test_requested_preservation_does_not_imply_work_remains(tmp_path):
    checks = (("tool", "4 passed in 0.15s"), ("assistant", "Implemented the new parser. The input archive is untouched."))
    preserved = episode(tmp_path, ("user", "Implement the new parser. Keep the input archive unchanged."), *checks)
    assert (preserved["state"], preserved["state_evidence"]) == ("completed", [3, 5])

    unaddressed = episode(tmp_path, ("user", "Implement the parser and update the input archive."), *checks)
    assert (unaddressed["state"], unaddressed["state_evidence"]) == ("active", [5])


@pytest.mark.parametrize("word", ["untouched", "unchanged"])
@pytest.mark.parametrize("constraint", ["the domestic shipping manifest", "the shipping manifest"])
def test_retained_artifact_does_not_excuse_an_explicitly_changed_target(tmp_path, constraint, word):
    p = episode(tmp_path,
                ("user", f"Update the Canadian shipping manifest. Keep {constraint} unchanged."),
                ("tool", "4 passed in 0.15s"),
                ("assistant", f"I fixed the validator. The Canadian shipping manifest is {word}."))
    assert (p["state"], p["state_evidence"]) == ("active", [5])


def test_exact_preservation_and_explicit_change_can_both_be_complete(tmp_path):
    p = episode(tmp_path,
                ("user", "Update the Canadian shipping manifest. Keep the domestic shipping manifest unchanged."),
                ("tool", "4 passed in 0.15s"),
                ("assistant", "I implemented the Canadian shipping manifest update. The domestic shipping manifest is untouched."))
    assert (p["state"], p["state_evidence"]) == ("completed", [3, 5])


def test_unrelated_untouched_artifact_cannot_match_one_shared_noun(tmp_path):
    p = episode(tmp_path,
                ("user", "Rebuild deployment packages. Keep the local recovery manifest unchanged."),
                ("tool", "4 passed in 0.15s"),
                ("assistant", "I completed the validation. The remote recovery manifest is untouched."))
    assert (p["state"], p["state_evidence"]) == ("active", [5])


def test_unknown_prior_evidence_is_distinct_from_current_debugging(tmp_path):
    prior = episode(
        tmp_path,
        ("user", "The old log just says a check passed. Was the report published?"),
        ("assistant", "The copied excerpt does not establish whether the report was published."),
    )
    assert (prior["state"], prior["state_evidence"]) == ("unknown", [3])

    active = episode(tmp_path, ("user", "Find the cause of the failing calculation."),
                     ("assistant", "I cannot determine the root cause yet. I'll compare the two execution paths."))
    assert (active["state"], active["state_evidence"]) == ("active", [3])
    assert items(active["episodes"][-1], "next") == ["I'll compare the two execution paths."]


def test_korean_scope_choices_distinguish_outputs_and_keep_their_raw_source(tmp_path):
    p = episode(tmp_path, ("user", "내보내기에서 마감 전 승인 건만 집계하도록 해주세요. 원본 입력은 그대로 두세요."))
    decisions = [item for item in p["episodes"][-1]["summary"]["items"] if item["kind"] == "decision"]
    assert [(item["text"], item["message_ids"]) for item in decisions] == [
        ("내보내기에서 마감 전 승인 건만 집계하도록 해주세요.", [1]), ("원본 입력은 그대로 두세요.", [1]),
    ]


def test_structured_tool_failure_overrides_pass_text(tmp_path):
    raw = bundle(("user", "Implement it"), ("tool", "2 passed"), ("assistant", "Completed."))
    raw["messages"][1]["tool_name"] = "unverified_custom_output"
    paths = HarnessPaths(project_root=tmp_path)
    assert er.build_episodes(paths, raw)["state"] == "active"
    raw["messages"][1]["is_error"] = True
    assert er.build_episodes(paths, raw)["state"] == "blocked"


@pytest.mark.parametrize(
    "output,tool_name,state",
    [
        ("2 passed", "custom_process", "active"),
        ("2 passed in 0.09s", "custom_process", "completed"),
        ("Expected output: 2 passed in 0.09s", "custom_process", "active"),
        ("1 failed in 0.09s", "custom_process", "active"),
        ("2 passed in 0.09s", "unsuccessful_process", "active"),
        ("Exit code 1", "unsuccessful_process", "active"),
        ("Expected output: 1 failed in 0.09s", "unsuccessful_process", "active"),
        ("====== 1 failed, 2 passed in 0.09s ======", "unsuccessful_process", "blocked"),
    ],
)
def test_structured_command_checks_need_a_test_summary(tmp_path, output, tool_name, state):
    raw = bundle(("user", "Implement it"), ("tool", output), ("assistant", "Completed."))
    raw["messages"][1]["tool_name"] = tool_name
    assert er.build_episodes(HarnessPaths(project_root=tmp_path), raw)["state"] == state


def test_failing_test_run_invalidates_earlier_pass(tmp_path):
    raw = bundle(
        ("user", "Implement it"),
        ("tool", "2 passed in 0.09s"),
        ("tool", "1 failed, 2 passed in 0.15s"),
        ("assistant", "Completed."),
    )
    raw["messages"][1]["tool_name"] = "custom_process"
    raw["messages"][2]["tool_name"] = "unsuccessful_process"
    assert er.build_episodes(HarnessPaths(project_root=tmp_path), raw)["state"] == "blocked"


def test_bold_action_label_captures_only_explicit_work(tmp_path):
    rows = (("user", "Implement it"), ("tool", "2 passed"))
    p = episode(tmp_path, *rows, ("assistant", "수정했습니다.\n- **다음 단계:** 설치 테스트"))
    assert p["state"] == "active"
    assert items(p["episodes"][-1], "next") == ["설치 테스트"]

    p = episode(tmp_path, *rows, ("assistant", "수정했습니다.\n- **다음 단계:** 필요 없음."))
    assert p["state"] == "completed"
    assert not items(p["episodes"][-1], "next")


def test_remaining_checks_under_next_heading_keep_origin_and_skip_examples(tmp_path):
    raw = bundle(
        ("user", "Verify the update"),
        ("assistant", "다음 단계: 아직 제안하는 중입니다."),
        ("assistant", "확인 범위입니다.\n```\n다음 단계: 예제입니다.\n```\n"
                      "**남은 검증**\n\n1. 설치 확인\n2. 첫 실행 확인\n\n**기록**\n- 테스트 통과"),
    )
    raw["messages"][1]["phase"] = "commentary"
    paths = HarnessPaths(project_root=tmp_path)
    projection = er.build_episodes(paths, raw)
    episode = projection["episodes"][-1]
    actions = [item for item in episode["summary"]["items"] if item["kind"] == "next"]
    assert [(item["text"], item["message_ids"]) for item in actions] == [
        ("설치 확인", [5]), ("첫 실행 확인", [5]),
    ]


def test_recovery_brief_uses_latest_authored_task_and_explicit_next(tmp_path):
    raw = bundle(
        ("user", "Inspect the original queue."),
        ("assistant", "Next: Archive queue output."),
        ("user", "New task: Verify recovery folders."),
        ("assistant", "**다음 단계**는 빈 경로를 확인하는 일입니다."),
    )
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)
    assert brief.task_title == "New task: Verify recovery folders."
    assert brief.episode_recovery["current_task"]["message_ids"] == [5]
    assert brief.next_actions == ["빈 경로를 확인하는 일입니다."]


def test_recovery_uses_applied_settings_table_with_final_answer_provenance(tmp_path):
    p = episode(
        tmp_path,
        ("user", "Apply the local capture policy."),
        ("assistant", "### Applied policy\n\n"
         "| Setting | Applied result |\n| --- | --- |\n"
         "| Capture | Current repository only |\n| External summaries | Disabled |\n\n"
         "| Proposed setting | Value |\n| --- | --- |\n| Capture | Every folder |"),
    )
    decisions = [item for item in p["episodes"][-1]["summary"]["items"] if item["kind"] == "decision"]
    assert [(item["text"], item["message_ids"]) for item in decisions] == [
        ("| Capture | Current repository only |", [3]),
        ("| External summaries | Disabled |", [3]),
    ]
    assert p["state"] == "active"


def test_codex_authored_choice_adds_decision_to_current_episode(tmp_path):
    def reply(answer):
        encoded = json.dumps([{"question": "Which workspace?", "answer": answer}])
        return f"<send_user_message_question_reply>\n{encoded}\n</send_user_message_question_reply>"

    raw = bundle(
        ("user", "Configure capture."),
        ("assistant", "Which workspace should capture cover?"),
        ("user", reply("Current project only")),
        ("user", reply("Every project")),
    )
    raw["messages"][2]["authenticated_user_reply"] = True
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)
    assert brief.task_title == "Configure capture."
    assert brief.decisions == ["Which workspace? Current project only"]
    assert brief.episode_recovery["episodes"][0]["message_ids"] == [1, 3, 5]
    assert brief.episode_recovery["episodes"][0]["summary"]["items"][-1]["message_ids"] == [5]

    long_question = reply("Current project only").replace("Which workspace?", "Details " * 50 + "Which workspace?")
    raw["messages"][2]["content"] = long_question
    choice = er.build_episodes(HarnessPaths(project_root=tmp_path), raw)["episodes"][0]
    assert items(choice, "decision")[0].endswith("Current project only")


def test_unchanged_cache_and_partial_recompute(tmp_path, monkeypatch):
    raw = bundle(("user", "One"), ("assistant", "Decision: use A"), ("user", "Two"), ("assistant", "Decision: use B"))
    paths = HarnessPaths(project_root=tmp_path)
    p = er.build_episodes(paths, raw)
    calls = []
    original = er._extract

    def count(rows, notes):
        calls.append(rows[0]["id"])
        return original(rows, notes)

    monkeypatch.setattr(er, "_extract", count)
    assert er.build_episodes(paths, raw, previous=p) == p and not calls
    raw["messages"][-1]["content"] = "Decision: use C"
    changed = er.build_episodes(paths, raw, previous=p)
    assert calls == [5] and changed["episodes"][0] == p["episodes"][0]
    assert changed["episodes"][1]["id"] == p["episodes"][1]["id"]
    assert changed["input_hash"] != p["input_hash"]


def test_preview_selected_apply_and_stale_review(tmp_path, capsys):
    root = tmp_path / "project"
    brief = seed(root, bundle(("user", "Which option?"), ("tool", "3 passed"), ("assistant", "Done. We chose SQLite.")))
    original = brief.recovery_json_path.read_bytes()
    folder = tmp_path / "review"
    cmd = ["rebuild-recovery-briefs", "--episodes", "--project-root", str(root), "--json"]
    assert main([*cmd, "--dry-run", "--preview-dir", str(folder)]) == 0
    assert json.loads(capsys.readouterr().out)["episode_states"] == {"completed": 1}
    assert brief.recovery_json_path.read_bytes() == original
    with pytest.raises(SystemExit):
        main(cmd)
    apply = [*cmd, "--apply-preview", str(folder), "--session-id", "test"]
    brief.recovery_json_path.write_text("{}", encoding="utf-8")
    assert main(apply) == 1
    assert "preview" in capsys.readouterr().out
    brief.recovery_json_path.write_bytes(original)
    assert main(apply) == 0
    updated = json.loads(brief.recovery_json_path.read_text(encoding="utf-8"))
    assert updated["summary_source"] == "episodes"
    assert not updated["next_actions"] and not updated["open_questions"]
    assert not any(i["code"] == "missing_next_step" for i in updated["quality_gate"]["issues"])


def test_recovery_search_and_withdrawal(tmp_path):
    paths = HarnessPaths(project_root=tmp_path)
    raw = bundle(("user", "Select storage"), ("assistant", "Decision: durable SQLite"), ("user", "New task: docs"))
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)
    kwargs = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki"}
    hits = search_knowledge("SQLite", mode="recovery", **kwargs)
    hit = next(h for h in hits if h.provenance[0].startswith("episode:"))
    assert json.loads(expand_hit(hit.hit_id, **kwargs).content)["start"] == 1
    write(tmp_path / "data/atoms/claims.jsonl", {"atom_id": "a", "session_id": "test", "text": "durable SQLite"})
    event, _ = propose_atom_revision(
        paths=paths,
        kind="retract",
        target="a",
        reason="wrong",
        evidence_refs=["codex-thread:test#messages=3"],
        event_time=datetime.now(timezone.utc).isoformat(),
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved")
    assert not search_knowledge("SQLite", mode="recovery", **kwargs)
    assert _load_brief(tmp_path, "test", {}) is None
    with pytest.raises(ValueError, match="stale"):
        expand_hit(hit.hit_id, **kwargs)
    new = build_recovery_brief("test", **kwargs, episodes=True)
    assert brief.decisions and not new.decisions


def test_default_brief_preserves_a_plain_decision_and_its_exact_identifier(tmp_path):
    decision = "Decision: set the gateway to archive-only mode under ACS_SMOKE_A16B2C."
    brief = seed(tmp_path, bundle(("user", "Record the gateway choice."), ("assistant", decision)))
    assert brief.decisions == [decision]
    assert brief.episode_recovery is None
    assert "ACSSMOKEA16B2C" not in json.dumps(brief.to_dict())
    current = search_knowledge(
        "ACS_SMOKE_A16B2C", mode="recovery", project_root=tmp_path, wiki_root=tmp_path / "wiki",
    )
    assert current and decision in current[0].snippet


def test_rebuilt_brief_cannot_replay_the_withdrawn_title_from_a_saved_hit(tmp_path):
    decision = "Use Greenbay route oakriver in production."
    original = bundle(("user", decision), ("assistant", f"Decision: {decision}"))
    seed(tmp_path, original)
    roots = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki"}
    build_recovery_brief("test", **roots, episodes=True)
    saved = next(h for h in search_knowledge("oakriver", mode="recovery", **roots)
                 if h.provenance[0] == "recovery:test")
    assert "oakriver" in expand_hit(saved.hit_id, **roots).hit.title
    paths = HarnessPaths(project_root=tmp_path)
    write(paths.data_dir / "atoms/claims.jsonl", {
        "atom_id": "route", "session_id": "test", "text": decision,
        "evidence_message_ids": [1], "source_refs": ["codex-thread:test#messages=1"],
    })
    event, _ = propose_atom_revision(
        paths=paths, kind="retract", target="route", reason="Routing decision withdrawn",
        evidence_refs=["codex-thread:test#messages=3"], event_time=datetime.now(timezone.utc).isoformat(),
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved")
    with pytest.raises(ValueError, match="stale"):
        expand_hit(saved.hit_id, **roots)
    build_recovery_brief("test", **roots, episodes=True)
    assert not search_knowledge("oakriver", mode="recovery", **roots)
    with pytest.raises(ValueError, match="stale"):
        expand_hit(saved.hit_id, **roots)
    assert json.loads((paths.exports_dir / "raw/codex/test.json").read_bytes()) == original


def test_episode_rollout_retires_saved_legacy_recovery_packet(tmp_path):
    seed(tmp_path, bundle(("user", "Choose storage."), ("assistant", "Decision: durable SQLite.")))
    roots = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki"}
    saved = next(h for h in search_knowledge("SQLite", mode="recovery", **roots)
                 if h.source_type == "recovery_packet")
    assert "SQLite" in expand_hit(saved.hit_id, **roots).content
    build_recovery_brief("test", **roots, episodes=True)
    current = search_knowledge("SQLite", mode="recovery", **roots)
    assert current and all(h.source_type == "recovery_brief" for h in current)
    with pytest.raises(ValueError, match="replaced"):
        expand_hit(saved.hit_id, **roots)
    assert "SQLite" in expand_hit(saved.hit_id, **roots, include_history=True).content


def test_auto_ranges_do_not_duplicate_or_reactivate_superseded_text(tmp_path):
    raw = bundle(
        ("user", "Choose old"),
        ("assistant", "Decision: oldvalue"),
        ("user", "Correction: newvalue"),
        ("assistant", "Implemented."),
        ("user", "New task: readme"),
    )
    raw["session"]["cwd"] = str(tmp_path / "workspace")
    write(tmp_path / "data/exports/raw/codex/test.json", raw)
    spec = {
        "project_id": "p",
        "aliases": [str(tmp_path / "workspace")],
        "tasks": [{"id": "t", "title": "Storage", "episodes": ["a"]}],
        "episodes": [{"id": "a", "source": "codex", "session_id": "test", "auto": True}],
    }
    index = import_memory(tmp_path, spec)
    assert len(index["reverse"]["session:codex:test"]) == 2
    opts = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki", "memory_project": "p"}
    assert not search_knowledge("oldvalue", **opts)
    assert search_knowledge("newvalue", **opts)
    assert import_memory(tmp_path, spec)["revision"] == 1


def test_segmented_backend_only_calls_changed_micro(tmp_path, monkeypatch):
    from agent_context_substrate.summarizer_backends import HeuristicSummarizerBackend
    from agent_context_substrate.summary_pipeline import SummaryOptions, build_v2_summary_artifacts

    monkeypatch.setenv("ACS_EPISODE_MICROS", "1")
    calls = []

    class Backend(HeuristicSummarizerBackend):
        def summarize_micro(self, evidence, **kwargs):
            calls.append(evidence.micro_id)
            return super().summarize_micro(evidence, **kwargs)

        def summarize_unit(self, **kwargs):
            calls.append("unit")
            return super().summarize_unit(**kwargs)

    raw = bundle(
        ("user", "Select storage"),
        ("assistant", "We chose SQLite because transactions matter."),
        ("user", "New task: docs"),
        ("assistant", "Updated the manual."),
    )

    def run():
        return build_v2_summary_artifacts(
            raw_bundle=raw,
            paths=HarnessPaths(project_root=tmp_path),
            options=SummaryOptions(session_id="test", packet_id="test", unit_title="Test", goal="Run"),
            backend_factory=lambda *args: Backend(),
        )

    run()
    assert len(calls) == 3 and calls[0] != calls[1] and calls[2] == "unit"
    run()
    assert len(calls) == 3
    raw["messages"][-1]["content"] = "Updated the guide."
    run()
    assert calls[3:] == [calls[1], "unit"]
    assert len(list((tmp_path / "data/cache/episode_micros").glob("*.json"))) == 3


def test_injection_only_skipped_and_unknown(tmp_path, capsys):
    root = tmp_path / "project"
    old = seed(root, bundle(("user", "Check this."), ("assistant", "Checked.")))
    before = old.recovery_json_path.read_bytes()
    write(root / "data/exports/raw/codex/test.json", bundle(("user", "<environment_context>not a task")))
    assert main(["rebuild-recovery-briefs", "--project-root", str(root), "--dry-run", "--episodes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["skipped_no_messages"] == ["test"]
    assert before == old.recovery_json_path.read_bytes()


def test_unrelated_ledger_events_do_not_disable_other_sessions(tmp_path):
    paths = HarnessPaths(project_root=tmp_path)
    raw = bundle(("user", "Choose storage"), ("assistant", "Decision: durable SQLite"))
    brief = {"session_id": "test", "episode_recovery": er.build_episodes(paths, raw)}
    write(tmp_path / "data/atoms/claims.jsonl", {"atom_id": "other-1", "session_id": "other", "text": "use XML"})
    event, _ = propose_atom_revision(
        paths=paths,
        kind="retract",
        target="other-1",
        reason="wrong",
        evidence_refs=["codex-thread:other#messages=1"],
        event_time=datetime.now(timezone.utc).isoformat(),
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved")
    assert not er.outdated(tmp_path, brief)
    assert er.build_episodes(paths, raw, previous=brief["episode_recovery"]) == brief["episode_recovery"]


def test_cross_episode_decision_keeps_all_evidence_without_misassignment(tmp_path):
    from agent_context_substrate.models import EvidenceBackedText, UnitSummaryV2

    raw = bundle(
        ("user", "Choose storage"),
        ("assistant", "SQLite"),
        ("user", "What about rollback?"),
        ("assistant", "Use the log."),
    )
    unit = UnitSummaryV2(
        unit_id="u",
        session_id="test",
        title="t",
        goal="g",
        state="legacy free text",
        decisions=[EvidenceBackedText("SQLite with a log", [3, 7], 0.9), EvidenceBackedText("invented", [999], 1)],
    )
    p = er.build_episodes(HarnessPaths(project_root=tmp_path), raw, unit)
    assert unit.state == "legacy free text"
    assert p["decisions"] == [
        {"text": "SQLite with a log", "message_ids": [3, 7], "episodes": sorted(e["id"] for e in p["episodes"])}
    ]
    assert all("SQLite with a log" not in items(e, "decision") for e in p["episodes"])


def test_cached_long_notes_rejected_if_prefix_changed(tmp_path):
    from agent_context_substrate.long_conversation import _fold, _messages, _pieces, cached_notes
    from agent_context_substrate.llm_runtime import LLMInputSafetyOptions
    from agent_context_substrate.evidence import build_micro_evidence_bundle

    safety = LLMInputSafetyOptions(max_input_chars=1200)
    raw = bundle(*[("user", f"Request {i} " + "x" * 200) for i in range(10)])
    evidence = build_micro_evidence_bundle(raw_bundle=raw, micro_id="m")
    path = tmp_path / "notes.json"
    parts = _pieces(_messages(evidence, safety=safety, max_chars=300), max_chars=600)
    _fold(
        parts[:-1],
        max_chars=300,
        llm=lambda *a: {"notes": [{"kind": "decision", "text": "A", "message_ids": [1]}]},
        path=path,
    )
    assert cached_notes(evidence, path, safety)[0]["text"] == "A"
    raw["messages"][0]["content"] = "Changed"
    changed = build_micro_evidence_bundle(raw_bundle=raw, micro_id="m")
    assert cached_notes(changed, path, safety) == []


def test_stale_hit_cannot_follow_a_changed_episode(tmp_path):
    raw = bundle(("user", "Test storage"), ("assistant", "Decision: durable SQLite"))
    seed(tmp_path, raw)
    opts = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki"}
    build_recovery_brief("test", **opts, episodes=True)
    hit = next(h for h in search_knowledge("SQLite", mode="recovery", **opts) if h.provenance[0].startswith("episode:"))
    raw["messages"][-1]["content"] = "Decision: durable JSON"
    write(tmp_path / "data/exports/raw/codex/test.json", raw)
    build_recovery_brief("test", **opts, episodes=True)
    with pytest.raises(ValueError, match="no longer current"):
        expand_hit(hit.hit_id, **opts)
