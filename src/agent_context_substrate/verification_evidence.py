"""Recognize test-runner evidence without interpreting or executing commands.

A positive result only means that checks ran and passed. The recovery state
also requires a supported execution report and no unresolved work.
"""

from __future__ import annotations

import re


_ANSI = re.compile(r"\x1b\[[\d;]*m")
_ILLUSTRATION = re.compile(
    r"(?im)^[ \t]*(?:\x60{3}|~{3}|(?:sample|expected|example|mock|illustrative) (?:output|result|log)|"
    r"(?:출력|결과)\s*예시|예상\s*(?:출력|결과)|(?:\$\s*)?(?:echo|printf|cat|type|get-content)\s+)"
)
_FAIL = re.compile(
    r"\b[1-9]\d*\s+(?:failed|errors?)\b|(?:exit[_ ]code|exited with code)\s*[:= ]\s*-?[1-9]\d*|"
    r"traceback \(most recent|^error:|^(?:--- )?fail(?:ed)?\b|실패했", re.I | re.M,
)
_PYTEST_DURATION = r"[ \t]+in[ \t]+\d+(?:\.\d+)?s(?:[ \t]+\(\d+:\d{2}:\d{2}\))?"
_PYTEST_COUNT = r"\d+[ \t]+(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)"
_PYTEST = re.compile(
    r"^[ \t]*(?:=+[ \t]*)?[1-9]\d*[ \t]+passed"
    r"(?:,[ \t]*\d+[ \t]+(?:skipped|xfailed|xpassed|deselected|warnings?))*"
    rf"(?P<duration>{_PYTEST_DURATION})?[ \t]*(?:=+)?[ \t]*$"
    r"|^[ \t]*(?:all checks|tests?) passed[.!]?[ \t]*$", re.I | re.M,
)
_FAILED_RUN = re.compile(
    rf"^[ \t]*(?:=+[ \t]*)?(?=[^\n]*\b[1-9]\d*[ \t]+(?:failed|errors?)\b)"
    rf"{_PYTEST_COUNT}(?:,[ \t]*{_PYTEST_COUNT})*{_PYTEST_DURATION}(?:[ \t]*=+)?[ \t]*$|"
    r"^test result: FAILED\.\s*\d+ passed;\s*[1-9]\d* failed\b|"
    r"^FAIL[ \t]+\S+[ \t]+\d+(?:\.\d+)?s$|^[ \t]*(?:Test Files|Tests)[ \t]+[1-9]\d* failed \(|"
    r"^[ \t]*\d+% tests passed, [1-9]\d* tests failed out of \d+\s*$|"
    r"^FAILED \((?:failures|errors)=[1-9]\d*[,)]", re.I | re.M,
)
_RUST = re.compile(r"^test result: ok\.[ \t]+[1-9]\d* passed;[ \t]+0 failed(?:;.*)?$", re.M)
_UNITTEST = re.compile(r"^Ran [1-9]\d* tests? in \d+(?:\.\d+)?s\n\s*OK(?: \(skipped=\d+\))?$", re.M)
_CTEST = re.compile(r"^[ \t]*100% tests passed, 0 tests failed out of [1-9]\d*[ \t]*$", re.M)
_GO = re.compile(r"^ok[ \t]+\S+[ \t]+\d+(?:\.\d+)?s(?:[ \t]+coverage: .*)?$", re.M)
_GO_VERBOSE = re.compile(
    r"^--- PASS: (?:Test|Benchmark|Example|Fuzz)\S*(?: \(\d+(?:\.\d+)?s\))?\nPASS$", re.M,
)
_TEST_FILES = re.compile(
    r"^[ \t]*Test Files[ \t]+([1-9]\d*) passed \(\1\)(?:;[ \t]*|\n[ \t]*)"
    r"Tests[ \t]+([1-9]\d*) passed \(\2\)[ \t]*$", re.M,
)
_BROWSER = re.compile(r"^[ \t]*[1-9]\d* passed(?: \(\d+(?:\.\d+)?(?:ms|s|m)\))?[ \t]*$", re.M)
_RUNNER = re.compile(
    r"^[ \t]*(?:\$[ \t]+)?(?:rtk (?:proxy )?)?(?:(?:npx|npm exec|pnpm|yarn) )?"
    r"(go test|playwright|vitest)\b", re.M,
)


def _passed(text: str, *, structured: bool) -> bool:
    if any(not structured or match["duration"] for match in _PYTEST.finditer(text)):
        return True
    if _RUST.search(text) or _UNITTEST.search(text) or _CTEST.search(text):
        return True
    # A single "PASS", "ok", green check or zero exit status is insufficient.
    # Require the runner and the corresponding summary from the same output.
    for match in _RUNNER.finditer(text):
        body = text[match.end():]
        if match[1] == "go test":
            if _GO.search(body) or _GO_VERBOSE.search(body):
                return True
        elif match[1] == "vitest" and _TEST_FILES.search(body):
            return True
        elif match[1] == "playwright" and _BROWSER.search(body) and re.search(r"^[ \t]*[✓✔]\s+\S", body, re.M):
            return True
    return False


def verification_result(row: dict) -> str | None:
    if row["role"] != "tool":
        return None
    if row.get("is_error"):
        return "failed"
    name = row.get("tool_name")
    if name and name not in ("custom_process", "unsuccessful_process"):
        return None
    text = _ANSI.sub("", row["content"]).replace("\r\n", "\n")
    if text.startswith("function_call ") or "[truncated]" in text or _ILLUSTRATION.search(text):
        return None
    if name == "unsuccessful_process":
        return "failed" if _FAILED_RUN.search(text) else None
    if _FAIL.search(text) or _FAILED_RUN.search(text):
        return None if name == "custom_process" else "failed"
    return "passed" if _passed(text, structured=bool(name)) else None
