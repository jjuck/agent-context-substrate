# Windows Codex 앱 설치 가이드

[English](./WINDOWS_CODEX_APP_SETUP.md) · [한국어 README](../README.ko.md) · [사용자 가이드](./USER_GUIDE.md) · [Operations](./OPERATIONS.md)

이 가이드에서 ACS 설치, hook 신뢰 검토, 로컬 설치 진단을 진행하세요. ACS는 Codex 원본 세션을 읽기 전용으로 읽고 설정된 project root 아래에 파생 artifact를 씁니다. 일상 검색, 수동 finalize, 선택적 wiki 갱신은 [사용자 가이드](./USER_GUIDE.md), artifact 동작은 [Pipeline](./PIPELINE.md)을 참고하세요.

## 1. 경로와 범위 선택

| 항목 | 기본값 / 예시 |
| --- | --- |
| Codex home | `%USERPROFILE%\.codex` |
| Codex metadata | `<CODEX_HOME>\state_5.sqlite` |
| Codex rollout | `<CODEX_HOME>\sessions\...\rollout-*.jsonl` |
| 일반 Codex workspace | `%USERPROFILE%\Documents\Codex`. ACS checkout을 포함할 필요 없음 |
| ACS project root | Clone한 `agent-context-substrate` checkout |
| ACS artifact | `<PROJECT_ROOT>\data\...` |
| Durable queue / worker 상태 | `<PROJECT_ROOT>\data\index\codex_jobs.sqlite3` / `codex_worker_status.json` |
| LLM Wiki | `%USERPROFILE%\Documents\LLM Wiki` (이식 가능한 default template. `--wiki-root`로 변경) |
| 설치된 plugin | `<CODEX_HOME>\plugins\agent-context-substrate` |
| Plugin registry | `codex plugin list`의 `agent-context-substrate@personal` (`Personal` 또는 `Created by you`로 표시될 수 있음) |
| User hook (명시적 선택) | `<CODEX_HOME>\hooks.json` |

`project_root`는 ACS가 결과물을 저장하는 폴더입니다. 새 설치의 기본값 `workspace_scope="all"`은 모든 작업 폴더를 대상으로 합니다. `workspace_scope="restricted"`에서는 `project_root`와 `allowed_workspace_roots`에 지정한 폴더 및 각 하위 폴더만 허용합니다. 수동 내보내기와 별도 감시기는 각각의 세션 선택 규칙을 따릅니다.

제한 모드에서는 종료 이벤트의 `cwd`와 대화 원본 첫 줄의 `session_meta.id`, `session_meta.cwd`를 대조합니다. 원본을 찾지 못하면 `thread_not_found`로 기록합니다. 소속을 확인할 수 없거나 ID가 다르면 건너뜁니다. 처리기는 저장 직전에 원본을 다시 검사합니다. 다른 폴더에서 이어진 대화에 허용 범위 밖의 `turn_context.cwd`가 있으면 대화 전체를 내보내지 않습니다. Windows의 일반 드라이브 경로와 `\\?\` 표기, UNC 공유 경로와 `\\?\UNC\` 표기는 같은 위치로 처리합니다. 경로가 다른 위치로 연결되면 실제 대상으로 허용 범위를 확인합니다.

Wiki root는 `AGENT_CONTEXT_SUBSTRATE_WIKI_ROOT`, `WIKI_PATH`, 설치된 `local_config.json["wiki_root"]`, `%USERPROFILE%\Documents\LLM Wiki` 순서로 결정됩니다. `--wiki-root`를 명시하지 않으면 setup은 사용자 이름이 박힌 절대 경로 대신 template을 저장합니다.

ACS checkout과 `.venv`를 유지하세요. Editable install이며 설치된 hook은 설정된 Python/project 경로를 참조합니다. 이동하거나 삭제하면 설정/설치를 갱신해야 합니다.

## 2. 준비물 확인

Python 3.11+, Git, PowerShell, 로컬 세션 파일을 제공하는 Codex runtime을 사용하세요. Obsidian은 선택 사항입니다. Bootstrap은 명령 존재 여부를 확인합니다. `py`나 `python`을 찾았다는 것만으로 선택된 interpreter 버전이나 Codex GUI hook 동작을 확인할 수는 없습니다. Codex는 보관된 세션과 오래된 세션의 rollout을 zstd로 압축해 `*.jsonl.zst`로 저장합니다. 이 파일을 읽으려면 hook이 쓰는 Python이 3.14 이상이거나 `zstandard` 패키지(`python -m pip install zstandard`)가 있어야 합니다. 없으면 ACS는 그 스레드를 건너뜁니다.

| 도구 | Bootstrap 설치 옵션 |
| --- | --- |
| Python | `-InstallMissingTools`, winget `Python.Python.3.13` |
| Git | `-InstallMissingTools`, winget `Git.Git` |
| Obsidian | `-InstallObsidian`, winget `Obsidian.Obsidian` |
| Codex 앱/CLI | 별도 설치. Bootstrap에서 설치하지 않음 |

일부 환경에서는 PATH의 `codex`가 Windows Codex 앱 CLI가 아니라 npm shim(`%APPDATA%\npm\codex.ps1`, `codex.cmd`)으로 해석됩니다. Setup script와 `doctor-codex`는 PATH 후보 전체와 `%LOCALAPPDATA%\Programs\OpenAI\Codex\bin`, `%LOCALAPPDATA%\OpenAI\Codex\bin`의 직접 `codex.exe` 후보를 보고합니다. 직접 `codex.exe`를 찾으면 `setup-codex`가 `local_config.json`에 `codex_cli_command`로 고정하므로 `summary_mode=auto`가 PATH 순서에 의존하지 않습니다.

도구 설치 후 PATH 갱신을 위해 새 terminal이 필요할 수 있습니다. Script는 `.venv`를 만들 때 `py -3`를 우선 사용합니다. Python이 여러 버전이면 생성된 interpreter를 확인하세요.

## 3. PowerShell에서 설치

저장소의 [설치 스크립트](../scripts/setup-codex-windows.ps1)를 실행합니다.

```powershell
git clone https://github.com/jjuck/agent-context-substrate.git agent-context-substrate
cd agent-context-substrate
powershell -ExecutionPolicy Bypass -File .\scripts\setup-codex-windows.ps1 -CheckOnly
```

`-CheckOnly`는 ACS setup 전에 종료합니다. 준비물 확인만 하려면 설치 switch **없이** 실행하세요. 도구 처리가 종료 지점보다 먼저 실행되므로 설치 switch와 조합하면 누락된 시스템 도구를 설치할 수 있습니다.

표시된 기본 경로로 ACS를 설치하세요.

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup-codex-windows.ps1
```

다른 wiki나 Codex home에는 `-WikiRoot`, `-CodexHome`을 지정하세요. `-ProjectRoot`는 editable install과 artifact에 사용할 ACS checkout을 선택합니다. ACS package가 있는 경로여야 하므로 다른 repository의 세션을 수집하려고 bootstrap의 이 옵션을 그 repository로 지정할 수는 없습니다. 누락된 도구 설치를 허용하려면:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup-codex-windows.ps1 -InstallMissingTools -InstallObsidian
```

Script는 `.venv` 생성, pip 갱신, `pip install -e .`로 ACS 설치 후 명시한 경로로 `setup-codex --yes`를 실행합니다. Setup은 wiki 초기화, bundled hook이 포함된 plugin/config 설치, 개인 marketplace/cache 등록, 사용 가능한 Codex CLI가 있으면 plugin registry 등록, 로컬 진단을 수행합니다. `--yes`는 setup 선택을 수락하며 hook 신뢰를 부여하지 않습니다.

`doctor-codex`가 `codex_plugin_registered=missing`을 보고하면 plugin 파일은 있으나 Codex가 plugin을 설치된 것으로 보지 않는 상태입니다. 수동으로 등록하세요.

```powershell
codex plugin add agent-context-substrate@personal --json
```

새 설치는 설치된 `local_config.json`에 다음 기본값을 씁니다.

```json
{
  "trigger_strategy": "hook-enqueue",
  "workspace_scope": "all",
  "allowed_workspace_roots": [],
  "summary_mode": "auto",
  "wiki_auto_mode": "apply-flexible",
  "wiki_write_judge_mode": "auto",
  "wiki_auto_min_score": 0.85
}
```

`hook-enqueue`에서 Stop hook은 `data/index/codex_jobs.sqlite3`에 durable job만 기록하고, 기회가 될 때 singleton `codex-worker`를 시작한 뒤 바로 반환합니다. Worker가 finalize pipeline(격리된 `codex exec` 요약과 heuristic fallback, 이후 write judge가 승인하는 flexible wiki patch)을 실행합니다. Job은 thread별 latest-wins이며 lease와 retry backoff를 사용하고 소진되면 dead-letter가 됩니다. Worker는 처리 전과 wiki 쓰기 직전에 rollout fingerprint를 다시 확인합니다. 새 Stop event만 큐에 들어가며 설치가 과거 기록을 backfill하지 않습니다. Judge를 쓸 수 없거나 `wiki_auto_min_score` 미만이면 ACS는 review-required proposal만 남기고 vault에 쓰지 않습니다.

0.2.2에서는 Stop 실행 경로를 하나만 설치합니다. `setup-codex`, wizard, 진단 복구의 기본값은 bundled plugin hook이며 전역 ACS user hook을 추가하지 않습니다. `setup-codex`와 `install-codex-plugin`은 `--install-user-hook`을 명시하면 user hook으로 전환하고 설치본의 bundled hook을 비웁니다. `setup-codex --no-user-hook`은 bundled 기본값을 선택하는 호환 옵션으로 유지되며 `--install-user-hook`과 함께 사용할 수 없습니다. Bundled 방식으로 되돌릴 때는 user hook에서 ACS handler만 제거하고 다른 handler는 보존합니다. Doctor는 bundled hook이 설치되어 있으면 `codex_user_hook_installed=not-required`로 보고합니다. Watcher는 별도로 시작하는 fallback입니다.

Windows bundled 명령은 shell별 `%PLUGIN_ROOT%` 확장 대신 Python에서 환경변수를 읽습니다. Marketplace cache는 manifest 버전 경로를 사용하며 실행 중인 host가 참조할 수 있는 이전 cache를 보존합니다. 재설치 후 Codex에서 개인 plugin을 갱신/재설치하고, 실제 로드된 버전과 hook을 확인한 다음 이전 cache 정리를 판단하세요.

기존 개인 marketplace 설치를 직접 재설치할 때는 `--personal-marketplace-root '<MARKETPLACE_ROOT>'`를 다시 지정하세요. 누락하면 파일을 변경하기 전에 거부하므로, 등록된 plugin 복사본은 그대로인데 user hook만 꺼지는 상태를 방지합니다. `setup-codex`는 선택한 marketplace root를 자동 전달합니다.

CLI가 준비된 뒤 경로를 대화형으로 검토하려면:

```powershell
.\.venv\Scripts\agent-context-substrate.exe setup-codex-wizard
```

Setup 파일을 쓰지 않고 ACS 설치 계획을 확인하려면:

```powershell
.\.venv\Scripts\agent-context-substrate.exe setup-codex --dry-run
```

## 4. 설치 상태와 runtime을 구분해 확인

ACS checkout에서 실행하세요.

```powershell
$AcsCli = '.\.venv\Scripts\agent-context-substrate.exe'
$AcsRoot = (Resolve-Path -LiteralPath '.').Path
$AcsWiki = "$env:USERPROFILE\Documents\LLM Wiki"
$AcsCodex = "$env:USERPROFILE\.codex"
& $AcsCli config-codex paths --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki
& $AcsCli config-codex show --codex-home $AcsCodex
& $AcsCli doctor-codex --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki --fail-on-issues
& $AcsCli diagnose-codex --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki
```

사용자 지정 경로를 골랐다면 변수 값을 바꾸세요. `config-codex paths`는 인수/기본값으로 계산한 경로를 표시합니다. `config-codex show`는 설치된 `local_config.json`을 읽습니다. 표시된 경로가 설치 설정에서 왔다고 가정하지 말고 둘을 비교하세요.

`doctor-codex`는 로컬 파일, 설정 일치, interpreter 버전, 데이터 디렉터리 쓰기 가능 여부를 확인합니다. `--fail-on-issues` 사용 시 필수 항목 실패는 0이 아닌 exit code를 반환합니다. 경고가 있어도 `ok=True`일 수 있습니다. `hook_support`는 ACS의 지원 가정을 표시하고 `hook_primary_installed`는 hook 파일을 확인합니다. 어느 값도 Codex가 hook을 로드·활성화·신뢰·실행했다는 증거가 아닙니다. 원본 metadata 존재 여부와 runtime 동작은 따로 확인해야 합니다.

`codex_plugin_registered`와, restricted 모드에서는 `codex_hook_recent_workspace_skips`(`allowed_workspace_roots` 밖의 최근 Stop)도 확인하세요. `codex-status`는 `trigger_strategy`, queue 경로와 건수(`queued`, `leased`, `retry`, `dead_letter`), 가장 오래된 대기 시간, worker 상태·heartbeat 경과·마지막 오류를 보고합니다. 대기 job이 없는 `idle` worker는 정상입니다.

`auto` 요약 경로에는 동작하는 Codex CLI가 필요합니다. 로그인된 Codex runtime을 호출하는 선택적 smoke로 확인하세요.

```powershell
& $AcsCli doctor-codex --summary-smoke --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki
```

Doctor가 `%USERPROFILE%\.codex\config.toml`의 `service_tier="default"`를 보고하면 해당 줄을 지우거나 `fast`, `flex` 같은 지원되는 값으로 바꾸세요. 생략하면 표준 속도입니다.

## 5. Hook 활성화와 신뢰

ACS는 plugin 디렉터리 아래 기본 `hooks/hooks.json`을 제공합니다. 공식 [plugin packaging 문서](https://developers.openai.com/plugins/build/plugins)는 기본 hook 탐색을 설명합니다. 탐색이나 plugin 설치/활성화가 non-managed command hook의 신뢰를 부여하지는 않습니다.

사용 중인 Codex runtime에서 ACS plugin이 활성화되어 있는지 확인한 뒤 Codex를 재시작하세요. Hook 검토는 앱에서 먼저 하세요. **Codex app -> Settings -> Hooks**를 열고 `agent-context-substrate` Stop hook을 찾아 명령이 설치된 ACS hook을 가리키는지 확인한 뒤 신뢰하세요. 버튼 이름은 빌드마다 다릅니다(Trust, Allow, Enable, "Hooks need review" 창의 `Trust all and continue`). CLI /hooks 또는 Hooks need review modal은 대체 경로입니다. CLI에서는 공식 [hooks 문서](https://developers.openai.com/docs/hooks)대로 `codex`를 열고 `/hooks`를 입력하세요. `codex`가 npm shim이면 setup/doctor가 보고한 직접 경로를 쓰세요.

`agent-context-substrate`, `codex_stop_finalize.py`, `Queueing Codex finalize job for Agent Context Substrate`에 해당하는 명령/경로를 검토하세요. 설치를 돕는 agent는 사용자 대신 hook을 신뢰하기 전에 먼저 물어야 합니다.

Full Access, sandbox 설정, approval mode는 hook 신뢰와 별개입니다. 재설치/복구를 포함해 hook 정의나 명령이 바뀌면 다시 검토해야 할 수 있습니다. ACS setup은 이 단계를 우회하지 않습니다. Runtime에 hook 검토 화면이 없거나 Stop event를 놓치면 수동 finalize나 watcher를 사용하세요.

실제 실행을 검증하려면 설정된 범위 안의 thread에서 Stop event가 발생한 뒤 해당 packet/recovery/ledger artifact를 확인하세요. 설치된 파일이나 정상 doctor report만으로는 충분하지 않습니다. `data/index/codex_hook_events.jsonl`에서 `enqueued`는 hook이 job을 기록했다는 뜻, `finalized`는 worker가 처리를 마쳤다는 뜻, `skipped`는 미처리를 뜻합니다. 설치본을 구분할 수 있도록 plugin root, script path, 실행 Python도 기록합니다. 범위 밖이라 건너뛴 경우(restricted 모드)에도 Codex 화면에는 hook 성공으로 표시될 수 있습니다. Codex UI 라벨이 여전히 `Running Stop hook: Finalizing Codex thread into Agent Context Substrate`로 보일 수 있으며, `hook-enqueue`에서는 enqueue 단계만을 뜻하므로 대기 job이 0이 될 때까지 `codex-status`도 확인하세요.

`retry`나 `dead_letter` job은 성공이 아닙니다. 확인하고 복구하세요.

```powershell
& $AcsCli codex-jobs list --status dead_letter
& $AcsCli codex-jobs retry --job-id '<ID>'
```

이후 `codex-jobs retry`가 출력하는 `next_command`로 drain하세요.

### 선택적 Codex SessionStart 복구

Codex 새 세션 시작 시 복구 요약을 추가하려면 설치된 ACS의 `local_config.json`에 `"codex_session_start_enabled": true`를 설정하세요. `true`는 JSON 불리언 값입니다. 플러그인 사본이 기준 설정 파일을 가리키면 그 파일을 수정하세요. `"workspace_scope": "restricted"`를 설정하고 `allowed_workspace_roots`를 확인하세요. 제한 범위에는 `project_root`와 추가로 허용한 폴더 및 각 하위 폴더가 포함됩니다.

`startup` 조건의 `SessionStart` 명령 훅을 등록하세요. ACS가 설치된 전용 Python의 실행 파일과 `local_config.json`이 있는 설치 플러그인 폴더를 지정합니다.

```text
"<ACS_PYTHON_EXE>" -I -m agent_context_substrate.codex_start --plugin-root "<INSTALLED_PLUGIN_ROOT>"
```

설치 과정에서 등록과 신뢰를 자동으로 처리하지 않습니다. **Codex 앱 → Settings → Hooks** 또는 CLI의 `/hooks`에서 이 훅을 별도로 검토하고 신뢰하세요. `"codex_session_start_enabled": false`로 설정하면 이 훅의 복구 기능을 끌 수 있습니다.

훅은 이미 처리된 산출물을 읽어 새 세션의 작업 폴더 또는 하위 폴더에서 가장 최근의 적격 복구 요약을 모델 문맥에 추가합니다. 현재 세션과 기본 14일보다 오래된 작업은 제외합니다. 이전 작업의 종료 시각이 있으면 다시 내보내도 최근 작업으로 간주하지 않습니다. 허용 범위 밖이거나 적격 복구 요약이 없으면 기본 설정에서 복구 문구 없이 시작합니다. 이 훅은 ACS 원장과 위키를 수정하지 않습니다. [격리 CLI 검증 절차](./CODEX_CLI_SMOKE.ko.md)

## 6. 수동 finalize 및 watcher fallback

Thread를 확인한 뒤 선택한 ID를 처리하세요.

```powershell
& $AcsCli codex-status --codex-home $AcsCodex
& $AcsCli codex-finalize --thread-id '<THREAD_ID>' `
  --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki
```

수동 처리는 hook 신뢰가 필요하지 않습니다. Watcher를 한 번 실행하려면:

```powershell
& $AcsCli codex-watch --once --idle-seconds 300 `
  --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki
```

`--once`는 조건에 맞는 idle thread의 artifact를 쓰며 dry-run이 아닙니다. 복구/backfill 도구이지 queue worker가 아니므로 상시 서비스로 무심코 실행하지 마세요. Watcher는 workspace 필터 없이 선택한 Codex home을 탐색하므로 다른 프로젝트의 오래된 세션도 `$AcsRoot`로 export할 수 있습니다. `--idle-seconds`를 높이면 최근 변경된 세션 처리가 늦춰질 뿐 오래된 세션은 여전히 대상이 될 수 있습니다. `processed=0`은 처리할 미처리 thread가 없었다는 뜻이며 hook 실행을 증명하지 않습니다. 계속 감시하려면 `--once`를 빼고 Ctrl+C로 중지하세요.

## 7. 진단·복구 및 wiki 열기

| 증상 | 확인 / 조치 |
| --- | --- |
| CLI executable이 없음 | `.venv` Python과 pip 출력 확인. Python 3.11+인지 확인 |
| 필수 doctor 항목 실패 | 해당 항목과 명시한 project/wiki/Codex 경로 확인 |
| Doctor는 정상인데 자동 packet 없음 | Plugin 활성화, hook 신뢰, Stop event 전달, `codex-status`의 queue/worker 상태, `workspace_scope` 확인 |
| `codex_plugin_registered=missing` | `codex plugin add agent-context-substrate@personal --json` 실행 |
| Codex 원본 파일 없음 | Runtime이 사용하는 Codex home에 로컬 세션이 있는지 확인 |
| 이동/갱신 후 hook 중지 | 설치 설정, Python 경로, hook 정의, 신뢰 비교 |
| Obsidian에 vault 없음 | 선택한 wiki 폴더를 직접 vault로 열기 |

필수 setup 항목이 실패하면 경로를 명시해 로컬 ACS 복구를 요청하세요.

```powershell
& $AcsCli diagnose-codex --fix --codex-home $AcsCodex `
  --project-root $AcsRoot --wiki-root $AcsWiki
```

필수 항목 실패 시 복구는 wiki 구조, plugin/config, bundled hook, marketplace asset에 대해 setup을 다시 실행합니다. 기존 ACS user hook 설치도 bundled 기본값으로 전환하며 다른 handler는 보존합니다. 모든 경고를 고치거나 누락 도구를 전부 설치하거나 신뢰를 부여하지는 않습니다. 이후 hook 변경을 검토하세요.

필요하면 Obsidian의 `Open folder as vault`로 `<WIKI_ROOT>`를 여세요. 기본 `packet-only`는 세션 결과를 ACS `data/`에 저장하며 검토한 wiki patch는 선택 사항입니다. 원본 세션, 파생 artifact, 로컬 설정, provenance는 비공개로 취급하고 공유 전에 확인하세요.
