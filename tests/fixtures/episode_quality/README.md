# Episode recovery quality

The development and admission splits each contain 16 independently written fictional tasks, eight in Korean and eight in English. Each includes seven active, three blocked, four completed, and two informational sessions with unknown work state. The fixtures contain no production conversations or account data. The admission split was frozen before the first development run and first scored after the candidate wheel had been frozen.

From the repository root, with the project's virtual environment active:

```powershell
rtk proxy .venv/Scripts/python.exe scripts/evaluate_episode_quality.py --expect-sha256 fff0ee86d9a949dc2504152c1b64fb962e7bd8f90b9e72cca0902f1791a6d62c

$EpisodeAdmissionHash = '41d4beec66ebf4006e0c77f3a49345e77ae18d39183669f120a8fc605090bd7c'
foreach ($EpisodeBuild in 'evidence-scope', 'recovery-rc2') {
    $EpisodeWheel = "dist/$EpisodeBuild/agent_context_substrate-0.2.3-py3-none-any.whl"
    rtk proxy .venv/Scripts/python.exe scripts/evaluate_episode_quality.py --fixture tests/fixtures/episode_quality/admission.json --expect-sha256 $EpisodeAdmissionHash --wheel $EpisodeWheel
    if ($LASTEXITCODE -ne 0) { throw "Episode evaluation failed for $EpisodeBuild" }
}
```

Use `--wheel PATH` to measure a built wheel and `--output PATH` to save the individual case results as JSON. Use `--require-thresholds` to return exit code 1 if any synthetic threshold fails. The evaluator checks the fixture hash before processing and verifies that imported raw message IDs and content match each fictional transcript. Each case runs through public Codex finalization and SessionStart rendering in its own temporary workspace, using local heuristic summarization with episode recovery enabled.

- A decision or action is recovered when its annotated phrase is visible in the appropriate SessionStart section and a matching structured item names the exact annotated raw message IDs. Case and whitespace differences are ignored. This check uses pre-annotated excerpts and does not evaluate paraphrases.
- The decision denominator is the number of individually labeled decisions. The next-action denominator is the number of active or blocked sessions with at least one explicit pending action. A session misses if it omits any required action or its source.
- The evaluator counts completion on unfinished sessions, unsupported completion evidence on correctly completed sessions, and emitted actions after actual completion. It also reports state and evidence agreement, stale content, and action text that did not match a label.
- The synthetic thresholds are at least 90% decision recovery, at most 20% incomplete-session next-action misses, and zero completion or completed-action errors. The original #34 acceptance criterion requires a human comparison against at least 30 organic sessions. These fixtures supply a synthetic regression measurement.

## Frozen wheel comparison

| Build | SHA-256 |
|---|---|
| Baseline `evidence-scope` | `49aa87bcb767928833ad21f385b68268154898ab5dede26e0270057ee55d6daf` |
| Candidate `recovery-rc2` | `51a9e839e01b676e0e46562dd63a32b38656fd2949a1568bb0a22a4f75476c79` |

| Split and build | Grounded decisions | Sessions missing a next action | State and exact evidence | False completion | Unsupported completion evidence | Completed with actions |
|---|---:|---:|---:|---:|---:|---:|
| Development baseline | 6/15 | 4/10 | 6/16 | 0/12 | 0/4 | 0/4 |
| Development candidate | 15/15 | 0/10 | 16/16 | 0/12 | 0/4 | 0/4 |
| Admission baseline | 2/17 | 9/10 | 9/16 | 0/12 | 0/4 | 0/4 |
| Admission candidate | 6/17 | 9/10 | 11/16 | 0/12 | 0/4 | 0/4 |

The candidate missed both admission thresholds. All 11 missing decision anchors were available only in items classified as requests. Of the 10 individual next-action labels missed, three were classified as requests, two as unverified, one as a proposal, and four had no matching structured text. The longest rendered brief had 543 characters against a 4,000-character limit. No stale decision or stale or unlabeled action was displayed in the admission runs.

The candidate showed 1 completed, 12 active, 1 blocked, and 2 unknown states. Three confirmed completions appeared active (`a01`, `a13`, `a14`), and two blocked sessions appeared active (`a07`, `a12`). Separately, an earlier segment in `a06` incorrectly showed completion after a simulated check. The current brief reported the work as active, so the segment error falls outside the session-level completion metric.

## Independent software development validation

`software.json` contains 30 fictional software development sessions, 15 in Korean and 15 in English. Eight are completed, eight are active, eight are blocked, and six have unknown work state. The fixture contains 167 messages, 31 decision labels, and 20 next-action labels. Its author used the evaluator contract and the plan's evaluation goals. The fixture was sealed before scoring, and the baseline and frozen candidate were each run once.

```powershell
$SoftwareEpisodeHash = '4475b2369063472cc1f4a6cfc7053b368e09b966897d555dbba4c36c26470b42'
$SoftwareEpisodeWheels = [ordered]@{
    'evidence-scope' = '49aa87bcb767928833ad21f385b68268154898ab5dede26e0270057ee55d6daf'
    'quality-rc3' = 'bf71ef3cb7a82fd3877d8095d61638c632d67573ff43892e7e8e229b8aa00fb0'
}
foreach ($SoftwareEpisodeBuild in $SoftwareEpisodeWheels.Keys) {
    $SoftwareEpisodeWheel = "dist/$SoftwareEpisodeBuild/agent_context_substrate-0.2.3-py3-none-any.whl"
    if ((Get-FileHash -LiteralPath $SoftwareEpisodeWheel -Algorithm SHA256).Hash -ne $SoftwareEpisodeWheels[$SoftwareEpisodeBuild]) {
        throw "Wheel hash differs for $SoftwareEpisodeBuild"
    }
    rtk proxy .venv/Scripts/python.exe -B scripts/evaluate_episode_quality.py --fixture tests/fixtures/episode_quality/software.json --expect-sha256 $SoftwareEpisodeHash --wheel $SoftwareEpisodeWheel
    if ($LASTEXITCODE -ne 0) { throw "Episode evaluation failed for $SoftwareEpisodeBuild" }
}
```

| Initial software validation run | Grounded decisions | Sessions missing a next action | State and exact evidence | False completion | Unsupported completion evidence | Completed with actions |
|---|---:|---:|---:|---:|---:|---:|
| Baseline `evidence-scope` | 1/31 | 16/16 | 4/30 | 0/22 | 0/8 | 0/8 |
| Candidate `quality-rc3` | 12/31 | 13/16 | 6/30 | 0/22 | 0/8 | 0/8 |

Both builds missed the decision and next-action thresholds. In the candidate, the recovery context omitted all 19 missed decision anchors and all 16 missed individual action anchors. Every displayed required anchor had the expected evidence IDs. The candidate missed a next action in eight of eight blocked sessions and five of eight active sessions. Neither build displayed a stale decision, stale action, or unlabeled action.

Both builds rendered all eight verified completions as active, including two sessions with explicit user acceptance. The candidate also rendered five blocked sessions and five unknown sessions as active. Each build rendered the correct state with unsupported evidence IDs in six sessions. These are synthetic results. The plan's separate human comparison against actual sessions remains required.
