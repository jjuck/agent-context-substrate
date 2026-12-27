import pytest

from agent_context_substrate.episode_recovery import build_episodes
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.verification_evidence import verification_result


def result(text, name="custom_process"):
    return verification_result({"role": "tool", "tool_name": name, "content": text})


@pytest.mark.parametrize("output", [
    "cargo test\n\ntest result: ok. 18 passed; 0 failed; 2 ignored; finished in 0.03s",
    "go test ./...\nok  example.invalid/storage 0.023s",
    "$ go test -v ./core\n--- PASS: TestNoDuplicateKeys (0.01s)\nPASS",
    "go test -v ./files\n--- PASS: TestOpen\n--- PASS: TestClose\nPASS\ngit status --short\n M files/io.go",
    "pnpm vitest run\r\n Test Files  3 passed (3)\r\n      Tests  23 passed (23)\r\n",
    "npx playwright test\n ✓ 1 bootstrap\n ✓ 2 cleanup\n 2 passed (2.2s)",
    "100% tests passed, 0 tests failed out of 9",
    "Ran 8 tests in 0.09s\n\nOK",
    "\x1b[32m8 passed in 1.21s\x1b[0m",
])
def test_structured_runner_success(output):
    assert result(output) == "passed"
    assert result(output, "unsuccessful_process") != "passed"
    assert result(output, "arbitrary_file") is None
    assert result("Expected output:\n" + output) is None
    assert result(output + "\n[truncated]") is None
    assert result(output + "\n2 failed in 0.95s") != "passed"


@pytest.mark.parametrize("output", [
    "ok", "PASS", "0 passed in 0.1s", "0 tests failed", "go test ./...\nok pkg (cached)",
    "3 passed", "cargo build\nFinished in 5s", "go test ./...\nPASS",
    "go test ./...\nPASS\n--- PASS: TestIncomplete (0.01s)",
    "go test ./...\n--- FAIL: TestOpen\n--- PASS: TestClose\nPASS",
    "go test ./...\n--- PASS: TestOpen\ngit diff\nPASS",
    "playwright test\n✓ Started\n1 failed",
    "vitest\n Test Files  2 passed (3)\n Tests  23 passed (23)",
    "vitest\n Test Files  3 passed (3)\n Tests  23 passed (24)",
    "echo 123\n4 passed in 0.1s", "~~~\n4 passed in 0.1s\n~~~",
    "test result: ok. 0 passed; 0 failed", "Ran 0 tests in 0.00s\nOK",
])
def test_incomplete_or_quoted_evidence_is_not_success(output):
    assert result(output) is None


@pytest.mark.parametrize("output", [
    "test result: FAILED. 12 passed; 1 failed", "FAIL  example.invalid/test 0.41s",
    "Test Files  1 failed (1)", "50% tests passed, 1 tests failed out of 2",
    "Ran 5 tests in 0.44s\n\nFAILED (failures=1)",
])
def test_recognized_runner_failure_is_distinct_from_an_unrelated_unsuccessful_command(output):
    assert result(output, "unsuccessful_process") == "failed"
    assert result("no matching files", "unsuccessful_process") is None


def test_runner_pass_does_not_complete_an_unverified_deployment(tmp_path):
    raw = {
        "session": {"id": "run", "source": "codex"},
        "messages": [
            {"id": 1, "role": "user", "content": "Ship the server upgrade."},
            {"id": 2, "role": "tool", "tool_name": "custom_process",
             "content": "go test ./service\nok  example.invalid/service 0.020s"},
            {"id": 3, "role": "assistant", "content": "Tests passed. The deployment is still pending."},
        ],
    }
    data = build_episodes(HarnessPaths(project_root=tmp_path), raw)
    assert data["state"] != "completed"
    assert any(item["kind"] == "verified" and item["message_ids"] == [2]
               for item in data["episodes"][0]["summary"]["items"])
