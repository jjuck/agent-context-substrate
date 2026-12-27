import json

import pytest

from agent_context_substrate.agent_llm_router import build_host_llm_request
from agent_context_substrate.llm_runtime import LLMInputSafetyOptions, prepare_llm_request
from agent_context_substrate.session_bundle import SessionBundle, SessionMessage
from agent_context_substrate.turn_summaries import summarize_turns


def _model_inputs(value: str, *, path_policy: str = "redact") -> list[str]:
    payload = {"evidence": {"content": value}}
    prepared = prepare_llm_request(payload, safety=LLMInputSafetyOptions(path_policy=path_policy))
    host = build_host_llm_request(payload, path_policy=path_policy)
    host_payload = json.loads(host["messages"][1]["content"])
    return [prepared["evidence"]["content"], host_payload["evidence"]["content"]]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            r"I reproduced it by moving `E:\Examples\NovaDesk` back to `D:\Examples\NovaDesk` while the app was closed.",
            "I reproduced it by moving `#` back to `#` while the app was closed.",
        ),
        (
            r"Moved C:\Example Folder\First Folder back to D:/Other Folder/Second Folder, then relaunched.",
            "Moved # back to #, then relaunched.",
        ),
        (
            "Copied `/home/user/first dir` to `/opt/private/second dir` and checked the log.",
            "Copied `#` to `#` and checked the log.",
        ),
        (
            r'Read "C:\Program Files (x86)\Local App\private.txt" and "/var/local/private notes/out.log".',
            'Read "#" and "#".',
        ),
        (
            r"Read C:\Program Files (x86)\Local App\private.txt; the check passed.",
            "Read #; the check passed.",
        ),
        (
            r"Loaded `\\filesrv\Private Share\NovaDesk` and `\\?\C:\Private Path\file.log`.",
            "Loaded `#` and `#`.",
        ),
        (
            r"Paths (\\filesrv\Private Share\NovaDesk) and (//backup/Other Share/recovery) were inaccessible.",
            "Paths (#) and (#) were inaccessible.",
        ),
        (
            r'{"from":"C:\\Users\\private\\Draft File","to":"D:\\Backups\\Draft File"}',
            '{"from":"#","to":"#"}',
        ),
        (
            r"Compare /private/My\ Files/file\:\[new\].log and /var/other; record relative docs/usage.md.",
            "Compare # and #; record relative docs/usage.md.",
        ),
        (
            "Opened file:///C:/Users/private/draft.txt, file:/home/user/private.txt and file://server/share.",
            "Opened #, # and #.",
        ),
        (
            r"Location:-C:\Users\private\script.py:218; verified.",
            "Location:-#:218; verified.",
        ),
        (
            "Read https://example.org/-C:/reference and (https://example.org/docs;details), then `/private/config`.",
            "Read https://example.org/-C:/reference and (https://example.org/docs;details), then `#`.",
        ),
        (
            r"Links: https://docs.example.com/content,C:\private\log.txt",
            "Links: https://docs.example.com/content,#",
        ),
    ],
)
def test_absolute_local_path_masking_matches_across_model_requests(value: str, expected: str) -> None:
    assert _model_inputs(value) == [expected.replace("#", "<REDACTED_LOCAL_PATH>")] * 2


@pytest.mark.parametrize("path_policy", ["allow", "redact"])
def test_path_policy_retains_secret_redaction(path_policy: str) -> None:
    value = r"File `C:\Local Files\out`; token=example-token, contact person@example.com"
    expected = value.replace("example-token", "<REDACTED_SECRET>").replace("person@example.com", "<REDACTED_EMAIL>")
    if path_policy == "redact":
        expected = expected.replace(r"C:\Local Files\out", "<REDACTED_LOCAL_PATH>")
    assert _model_inputs(value, path_policy=path_policy) == [expected] * 2


def test_bare_path_does_not_swallow_adjacent_secret_assignment() -> None:
    expected = "Read <REDACTED_LOCAL_PATH> token=<REDACTED_SECRET>, then rerun."
    assert _model_inputs(r"Read C:\local\file token=example-token, then rerun.") == [expected] * 2


def test_local_turn_summary_retains_the_condition_from_the_redacted_message() -> None:
    bundle = SessionBundle(
        "path-move",
        [
            SessionMessage(1, "user", "How did you reproduce the error?"),
            SessionMessage(
                2, "assistant", r"Move `E:\Local\NovaDesk` back to `D:\Local\NovaDesk` while the app is closed."
            ),
        ],
    )
    (turn,) = summarize_turns(bundle, "path-move")
    assert turn.summary == "[2] Move `<REDACTED_LOCAL_PATH>` back to `<REDACTED_LOCAL_PATH>` while the app is closed."
    assert turn.message_ids == [1, 2]
