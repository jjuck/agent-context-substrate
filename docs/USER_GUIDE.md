# Agent Context Substrate 사용자 가이드

[English](./USER_GUIDE.en.md) · [한국어 README](../README.ko.md) · [Windows 설치](./WINDOWS_CODEX_APP_SETUP.ko.md)

ACS는 Hermes, Codex, Claude Code 세션을 로컬 context packet, 복구 브리프, 검색 가능한 근거로 정리합니다. 이 문서는 일상 사용을 다룹니다. 유지 관리는 [Operations](./OPERATIONS.md), artifact 처리 과정은 [Pipeline](./PIPELINE.md)을 참고하세요.

## 1. 작업 선택

| 작업 | 시작 위치 |
| --- | --- |
| Windows Codex 설치 | [설치·hook 신뢰·진단 전용 가이드](./WINDOWS_CODEX_APP_SETUP.ko.md) |
| Claude Code 설치 | [Claude Code 설치](./CLAUDE_CODE_SETUP.ko.md) |
| Hermes 설치 | 3절 |
| Codex thread 수동 처리, queue 확인, watcher 실행 | 4절 |
| 이전 맥락 검색·복구 | 5절 |
| 검토할 wiki 변경 제안 | 6절 |
| artifact 누락 진단 | 8절 |

기본값은 `packet-only`입니다. raw export → summary → context packet → lint → recovery → ledger 순서로 처리하며, 기계용 artifact를 ACS `data/` 아래에 저장합니다. 세션 페이지를 Obsidian에 자동 승격하지 않습니다. V2 summary와 wiki 승격은 선택적인 추가 단계입니다.

## 2. 경로 확인

| 경로 | 용도 |
| --- | --- |
| `<PROJECT_ROOT>` | `data/`를 포함하는 ACS artifact 범위. 보통 ACS checkout |
| `<WIKI_ROOT>` | 사람이 읽는 LLM Wiki / Obsidian vault |
| `<HERMES_AGENT_ROOT>` | 기존 Hermes Agent checkout과 실행 환경 |
| `HERMES_HOME/state.db` (보통 `~/.hermes/state.db`) | Hermes 원본 세션 |
| `<CODEX_HOME>/state_5.sqlite`, `sessions/**/rollout-*.jsonl` | 로컬 Codex metadata/event. ACS는 읽기 전용으로 접근 |

세션 처리, 검색, hit 확장에 같은 project/wiki root를 사용하세요. `--project-root .`는 현재 디렉터리의 ACS 데이터를 뜻하며 컴퓨터의 모든 프로젝트를 뜻하지 않습니다. `project_root`는 workspace 경계가 아닙니다. 새 Codex 설치는 `workspace_scope="all"`을 사용하므로 어떤 workspace의 Stop도 처리 대상입니다. Restricted 설치(`workspace_scope="restricted"`와 `allowed_workspace_roots`)는 허용 목록 밖의 payload `cwd`를 건너뜁니다. Watcher의 범위는 다르므로 4절을 참고하세요.

| Artifact | `<PROJECT_ROOT>` 아래 위치 |
| --- | --- |
| Hermes raw export | `data/exports/<session_id>.json` |
| Codex raw export | `data/exports/raw/codex/<thread_id>.json` |
| Packet | `data/exports/context_packets/<id>.{json,md}` |
| Recovery | `data/exports/recovery/<id>.json` |
| Lint report | `data/exports/lint/` |
| Ledger / watcher 상태 | `data/index/` |
| 선택적 evidence / V2 summary | `data/exports/evidence/`, `data/exports/summaries/` |
| 선택적 claim / promotion / patch | `data/atoms/`, `data/promotions/`, `data/wiki_patches/` |

Obsidian은 실행에 필수가 아닙니다. 페이지를 읽고 정리하려면 `<WIKI_ROOT>`를 vault로 여세요. 초기화는 wiki 구조를 만들지만 Obsidian vault를 등록하거나 열지는 않습니다.

## 3. Hermes 설치 및 활성화

ACS checkout에서 Python 3.11+를 사용하세요. 꺾쇠 괄호 placeholder를 모두 실제 값으로 바꾸세요. 아래 예시는 POSIX shell 기준입니다. Windows Codex 설치에는 전용 PowerShell 안내가 있습니다.

```bash
cd '<PROJECT_ROOT>'
python -m venv .venv
. .venv/bin/activate
python -m pip install -e .
agent-context-substrate init-wiki --wiki-root '<WIKI_ROOT>'
agent-context-substrate install-plugin \
  --hermes-home ~/.hermes --project-root '<PROJECT_ROOT>' \
  --wiki-root '<WIKI_ROOT>'
agent-context-substrate install-context-engine \
  --hermes-agent-root '<HERMES_AGENT_ROOT>' \
  --project-root '<PROJECT_ROOT>' --wiki-root '<WIKI_ROOT>'
```

기존 설치를 갱신하려면 두 install 명령에 `--overwrite`를 추가하세요. 설치된 asset을 백업하고 교체합니다. Plugin/context engine 옆에 기기별 `local_config.py`를 기록합니다.

기존 Hermes 실행 환경에서 plugin을 켜세요.

```bash
cd '<HERMES_AGENT_ROOT>'
. venv/bin/activate
hermes plugins enable agent-context-substrate
```

Hermes 설정의 다른 항목을 유지하면서 아래 값을 선택하세요.

```yaml
plugins:
  enabled:
    - agent-context-substrate
context:
  engine: agent_context_substrate
```

Plugin은 finalize hook과 Telegram 명령을 제공합니다. Context engine은 `wiki_recovery_context`, `wiki_knowledge_search`, `wiki_knowledge_expand`를 제공합니다. Asset을 설치하는 것만으로 두 구성 요소가 활성화되지는 않습니다.

실행 중인 gateway는 Telegram `/restart` 또는 `hermes gateway restart`로 재시작하세요. 이어 ACS 환경에서 점검하세요.

```bash
cd '<PROJECT_ROOT>'
. .venv/bin/activate
agent-context-substrate doctor \
  --hermes-home ~/.hermes --project-root '<PROJECT_ROOT>' \
  --wiki-root '<WIKI_ROOT>' --hermes-agent-root '<HERMES_AGENT_ROOT>' \
  --fail-on-issues
```

### Hermes 기본값과 제어

환경 변수는 설치된 로컬 설정보다 우선합니다. 아래 suffix 앞에 `AGENT_CONTEXT_SUBSTRATE_`를 붙이세요.

| Suffix | 기본값 | 효과 |
| --- | --- | --- |
| `PROJECT_ROOT` | 설치된 로컬 값, 없으면 `~/.hermes/agent-context-substrate` | ACS 데이터 범위 |
| `WIKI_ROOT` | 설치된 로컬 값, 없으면 `~/LLM Wiki` | Wiki 위치 |
| `AUTO_FINALIZE` | `true` | `false`로 자동 finalize 중지 |
| `MIN_MESSAGE_COUNT` | `3` | 더 짧은 세션 제외 |
| `ALLOWED_SOURCES` | `telegram,cli` | 자동 처리할 세션 source |
| `GATEWAY_POLICY` | `trigger-only` | Gateway hook은 trigger/backstop 역할 |
| `PROMOTION_MODE` | `packet-only` | 자동 결과를 ACS artifact에 저장 |
| `SKIP_TITLE_PATTERNS` | 비어 있음 | 건너뛸 제목 패턴, 쉼표로 구분 |
| `SUMMARY_MODE` | 비어 있음 | V2 summary 생성은 선택 사항 |
| `SUMMARY_JUDGE_MODE` | `off` | 선택적인 artifact 전용 평가 |

Gateway-source 세션은 기본적으로 제외됩니다. 환경 변수를 바꾸면 해당 Hermes 프로세스를 재시작하세요. Legacy `PROMOTION_MODE=full`은 wiki 페이지를 씁니다. 그 동작을 원할 때만 사용하세요.

| Telegram 명령 | 작업 |
| --- | --- |
| `/harness` | 상태, 경로, 정책 확인 |
| `/packet <session_id>` | 설정된 정책으로 선택한 세션 처리 |
| `/wiki-resume <session_id>` | 해당 복구 브리프 표시 |
| `/wiki-lint` | Wiki 및 artifact 일관성 점검 |

## 4. MCP 없이 Codex 처리

[Windows 설치 가이드](./WINDOWS_CODEX_APP_SETUP.ko.md)에 따라 설치하고 hook 신뢰를 검토하세요. MCP server는 없습니다. 새 설치는 `trigger_strategy=hook-enqueue`를 사용합니다. Plugin Stop hook은 `data/index/codex_jobs.sqlite3`에 durable job만 기록하고 singleton worker를 시작하며, worker가 백그라운드에서 finalize를 실행합니다(thread별 latest-wins, backoff 재시도, dead-letter 상태, 처리 전과 wiki 쓰기 전 rollout fingerprint 확인). 새 Stop event만 큐에 들어가며 과거 기록은 자동 backfill하지 않습니다. Hook은 **Codex app -> Settings -> Hooks**에서 신뢰하세요(CLI /hooks 또는 Hooks need review modal은 대체 경로). Hook 신뢰는 Full Access, approval mode, sandbox 설정과 별개입니다.

Queue와 worker 확인, 수동 drain, 실패 job 복구:

```powershell
& $AcsCli codex-status --codex-home $AcsCodex
& $AcsCli codex-worker --plugin-root '<INSTALLED_PLUGIN_ROOT>' --max-jobs 1
& $AcsCli codex-jobs list --status dead_letter
& $AcsCli codex-jobs retry --job-id '<ID>'
```

`codex-status`는 queue 건수(`queued`, `leased`, `retry`, `dead_letter`)와 worker heartbeat, 마지막 오류를 보여줍니다. `codex-jobs retry`는 원인 수정 뒤 drain에 쓸 `next_command`를 출력합니다.

ACS checkout의 PowerShell에서 경로를 명시하세요.

```powershell
$AcsCli = '.\.venv\Scripts\agent-context-substrate.exe'
$AcsRoot = (Resolve-Path -LiteralPath '.').Path
$AcsWiki = "$env:USERPROFILE\Documents\LLM Wiki"
$AcsCodex = "$env:USERPROFILE\.codex"
& $AcsCli codex-status --codex-home $AcsCodex
& $AcsCli codex-finalize --thread-id '<THREAD_ID>' `
  --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki
```

`codex-status`에서 thread ID를 고르세요. 수동 finalize는 packet, recovery, lint, ledger artifact를 쓰며 hook 신뢰가 필요하지 않습니다. 원본 파일은 읽기 전용으로 유지됩니다.

현재 idle 상태인 thread를 한 번 처리하려면:

```powershell
& $AcsCli codex-watch --once --idle-seconds 300 `
  --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki
```

이 명령은 dry-run이 아니라 실제 처리 명령이며, 복구/backfill용이지 queue worker가 아닙니다. 선택한 Codex home 전체에서 세션을 찾으며 workspace 필터는 적용하지 않습니다. 조건에 맞는 오래된 thread도 선택한 ACS root로 export될 수 있습니다. Idle 기준을 높이면 최근 변경된 thread의 처리가 늦춰질 뿐, 오래된 thread가 제외되지는 않습니다.

계속 감시하려면 `--once`를 빼세요. `--interval-seconds`로 polling 간격을 설정하고 Ctrl+C로 중지합니다. Watcher는 처리한 rollout fingerprint를 `data/index/codex_watcher_state.json`에 기록합니다.

새 Codex 설치의 기본값은 `summary_mode=auto`, `wiki_auto_mode=apply-flexible`, `wiki_write_judge_mode=auto`, `wiki_auto_min_score=0.85`입니다. `auto`는 hook을 끈 격리된 읽기 전용 `codex exec`에 제한된 JSON 입력을 주고 반환된 strict JSON을 검증합니다. Timeout, CLI 실패, 잘못된 JSON, lint 실패 시 heuristic summary로 fallback하고 `fallback_from` / `fallback_reason`을 기록합니다. 요약과 judge의 모델은 `gpt-6.2-sol`(일반 속도)이고 `summary_model`로 바꿉니다. 계정에서 쓸 수 없으면 CLI 기본 모델을 씁니다. ACS는 Codex CLI 로그인을 재사용하며 Codex OAuth token을 읽지 않습니다. `setup-codex`는 감지한 직접 `codex.exe`를 `codex_cli_command`로 고정합니다. 수동 finalize도 같은 정책 flag를 받습니다.

```powershell
& $AcsCli codex-finalize --thread-id '<THREAD_ID>' `
  --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki `
  --summary-mode auto --wiki-auto-mode apply-flexible --wiki-write-judge-mode auto
& $AcsCli doctor-codex --summary-smoke
```

`doctor-codex --summary-smoke`는 로그인된 Codex runtime을 호출하는 선택적 확인입니다. Doctor가 Codex `config.toml`의 `service_tier="default"`를 보고하면 삭제하거나 `fast`, `flex` 같은 지원되는 값을 쓰세요.

## 4a. Claude Code 세션 처리

Claude Code도 같은 Stop hook, durable queue, worker 흐름을 따릅니다(`data/index/claude_jobs.sqlite3`, Codex와 finalize lock 공유). `setup-claude`로 설치한 뒤 `claude-status`, `claude-jobs`, `claude-worker`를 사용하세요. [Claude Code 설치](./CLAUDE_CODE_SETUP.ko.md)를 참고하세요.

## 5. 맥락 검색·복구

새 세션에 전달할 복구 요약을 미리 보려면 작업 폴더에서 다음 명령을 실행합니다. `--project-root`는 수집된 `data/`를 담고 있는 상위 폴더입니다.

```bash
agent-context-substrate session-context --project-root '<PROJECT_ROOT>' --cwd . --json
```

기본값은 최근 14일, 최대 4,000자입니다. `--cwd`는 하위 폴더까지 포함하므로 여러 프로젝트를 담은 상위 폴더에서 실행하면 다른 프로젝트의 요약이 선택될 수 있습니다. 특정 폴더의 대화만 찾으려면 아래 검색 예제에서 `--workspace`에 기록 당시의 정확한 절대 경로를 지정하세요. 미리보기만으로 실제 앱에서 훅이 실행됐는지는 알 수 없습니다.

Codex 새 세션에 복구 요약을 선택적으로 추가할 수 있습니다. 적용 중인 ACS `local_config.json`에 JSON 불리언 값 `"codex_session_start_enabled": true`를 설정하세요. ACS가 설치된 전용 Python으로 `"<ACS_PYTHON_EXE>" -I -m agent_context_substrate.codex_start --plugin-root "<INSTALLED_PLUGIN_ROOT>"`를 실행하는 `SessionStart` 훅을 `startup` 조건으로 등록하세요. 설치 과정에서 이 훅을 자동 등록하거나 신뢰하지 않습니다. 제한 범위에서는 새 세션의 작업 폴더나 하위 폴더에서 가장 최근의 적격 복구 요약을 읽으며, 현재 세션과 기본 14일보다 오래된 작업은 제외합니다. 요약은 모델 문맥에 추가되며 원장과 위키는 그대로 유지됩니다. [Windows 설정 상세 절차](./WINDOWS_CODEX_APP_SETUP.ko.md#선택적-codex-sessionstart-복구) · [격리 CLI 검증 절차](./CODEX_CLI_SMOKE.ko.md)

설치된 CLI를 각 shell에서 사용하세요. 아래 예시는 POSIX 줄 이어쓰기 기준입니다.

```bash
agent-context-substrate search-knowledge \
  --query 'deployment decision' --mode knowledge \
  --project-root '<PROJECT_ROOT>' --wiki-root '<WIKI_ROOT>'
agent-context-substrate expand-hit \
  --hit-id '<HIT_ID>' --project-root '<PROJECT_ROOT>' --wiki-root '<WIKI_ROOT>'
```

검색 결과의 `hit_id`를 복사하세요. 복구 브리프에는 `--mode recovery`, 관계 탐색에는 `--mode graph`를 사용합니다. `--limit`, `--json`으로 결과를 조정합니다. `--include-raw`는 Hermes 원본 메시지를 포함하는 옵션이며 Codex home을 임의로 스캔하는 옵션이 아닙니다. Raw-message hit는 snippet/provenance를 제공하며 전체 확장은 비활성화되어 있습니다.

검색은 wiki 페이지, export된 packet, recovery 및 지원되는 artifact를 읽습니다. Codex 근거는 export를 통해 사용할 수 있습니다. 검색과 확장은 Obsidian을 수정하지 않습니다. 기본 제외 wiki 폴더는 `.obsidian/`, `_system/`, `90 보관/`입니다.

작업을 이어갈 때는 프로젝트명과 필요한 항목을 함께 적으세요. 예를 들어 “Zephyr에서 남은 점검은 어디부터야?”처럼 물을 수 있습니다. 영문 약칭과 반복된 한글 제목은 원문에서 작업 폴더를 하나로 확인할 수 있을 때만 보조 단서로 씁니다. 과거의 철회된 판단도 확인하려면 `--include-history`를 사용하세요.

같은 이름의 프로젝트가 여러 개라면 기록 당시의 작업 폴더를 `--workspace`로 지정하세요. 폴더와 하위 폴더는 별개입니다. 대화 원문이나 원문과 대조한 요청별 요약만 사용하고, 폴더가 불분명한 자료와 위키는 제외합니다. 훅 수집 범위는 유지됩니다.

```powershell
$workspace = (Get-Location).Path
agent-context-substrate recall "최근 결정" --workspace $workspace
agent-context-substrate search-knowledge --workspace $workspace --query "수집 상태" --json
agent-context-substrate expand-hit --workspace $workspace --hit-id "<HIT_ID>"
```

이력은 `--include-history`로 확인합니다. `recall --open`과 `expand-hit`에도 같은 폴더를 지정하세요. [범위와 검증 방법](PIPELINE.md#같은-이름의-작업-폴더-구분)

## 6. 선택적 V2 summary → claim → 검토한 wiki patch

다음 V2 build 명령은 **Hermes session ID**를 받습니다. 근거를 포함한 summary가 필요할 때 실행하세요.

```bash
agent-context-substrate build-context-packet \
  --session-id '<SESSION_ID>' --packet-id '<PACKET_ID>' \
  --task-title '<TASK>' --macro-context '<CONTEXT>' \
  --unit-title '<UNIT>' --goal '<GOAL>' \
  --summary-mode heuristic --summary-cache on --project-root '<PROJECT_ROOT>'
```

`heuristic`은 로컬에서 결정적으로 실행됩니다. `custom-command`는 JSON stdin/stdout을 처리하는 `--summarizer-command`가 필요합니다. `agent-llm`, `hybrid`는 LLM router를 제공하는 host integration이 필요하며 standalone CLI는 router를 제공하지 않습니다. `--summary-judge-mode hybrid`는 summary mode가 필요하지만 router 없이도 실행할 수 있습니다. Router가 없거나 실패하면 `judge_unavailable`과 함께 degraded mechanical verdict를 반환합니다. Semantic 판단에는 정상적인 host router가 필요합니다. Judge는 patch를 적용하는 대신 평가 artifact를 만듭니다.

V2 summary가 준비되면 같은 ACS root에서 진행하세요.

```bash
cd '<PROJECT_ROOT>'
agent-context-substrate extract-atoms --packet-id '<PACKET_ID>' --project-root .
agent-context-substrate propose-promotions --packet-id '<PACKET_ID>' --project-root .
agent-context-substrate plan-wiki-patches \
  --promotion-file 'data/promotions/<PACKET_ID>.json' \
  --wiki-root '<WIKI_ROOT>' --project-root .
agent-context-substrate apply-wiki-patch \
  --patch-file 'data/wiki_patches/<PACKET_ID>.json' \
  --wiki-root '<WIKI_ROOT>' --project-root .
```

패키지된 Codex 자동화는 flexible patch(`apply-flexible`)를 계획합니다. 새 페이지는 root의 `<Title>.md`로 가고, category/type metadata, source, wikilink, index가 의미를 담습니다. Write judge가 정확한 candidate ID를 고르며 근거, 안전한 경로, 작업 유형, 현재 페이지 hash에 대한 기계적 검사도 계속 적용됩니다. Judge 실패나 낮은 신뢰도는 vault를 쓰지 않고 검토 필요 proposal을 남깁니다. Standalone `plan-wiki-patches`는 `--write-mode flexible`을 주지 않으면 기존 managed claim block을 유지하며, flexible proposal은 승인된 judge verdict가 없으면 proposal-only입니다.

Planning은 `pending` candidate를 사용합니다. 생성된 JSON/Markdown의 근거, 대상, diff를 검토하세요. `review-promotion --candidate-id '<ID>' --preview-evidence --project-root .`는 상태를 바꾸지 않고 미리 보여줍니다. Planning과 기본 patch 적용은 wiki 페이지를 쓰지 않습니다.

쌓인 후보는 `review-queue`로 한꺼번에 정리합니다. 쓰는 동작은 `--yes`가 없으면 미리보기만 합니다.

```bash
agent-context-substrate review-queue show --project-root .                     # 페이지별 대기 수, 중복, 나이
agent-context-substrate review-queue show --group-by packet --project-root .
agent-context-substrate review-queue dedupe --project-root . --yes             # 같은 페이지에 같은 주장이면 duplicate
agent-context-substrate review-queue expire --older-than-days 30 --project-root . --yes
agent-context-substrate review-queue reject --target-page '<PAGE>' --note '<이유>' --project-root . --yes
agent-context-substrate review-queue accept --packet-id '<PACKET_ID>' --project-root . --yes
```

`accept`와 `reject`에는 필터(`--candidate-id`, `--target-page`, `--packet-id`, `--kind`, `--older-than-days`, `--max-confidence`)가 하나 이상 필요합니다. 상태는 `pending`인 후보만 바뀝니다. 세션이 다시 finalize되어 후보 파일이 새로 써져도, 같은 주장에 대한 검토 결과와 처음 대기열에 들어간 시각(`created_at`)은 유지됩니다. 다른 packet에서 이미 대기 중이거나 반영된 주장이 새로 나오면 처음부터 `duplicate`(`duplicate_of`에 원래 후보)로 기록됩니다.

제안과 dry-run 결과를 검토한 뒤 apply 명령에 `--apply`를 추가해 다시 실행하세요. 사람의 검토는 workflow 요건이며 CLI가 강제하는 승인 gate는 아닙니다. 현재 alpha operation은 페이지 생성, managed claim block, section append를 다룹니다. 지원하지 않거나 충돌하는 변경은 건너뜁니다. 새 seed 페이지와 언어 metadata를 검토한 뒤 정리된 지식으로 사용하세요. 자세한 내용은 [Pipeline](./PIPELINE.md)을 참고하세요.

## 7. Wiki 언어와 lint 관리

초기화된 vault에는 `Home.md`, `index.md`, `SCHEMA.md`, `log.md`, 번호가 붙은 콘텐츠 폴더, `_system/`이 있습니다. 언어 설정은 `_system/config.yaml`, template은 `_system/templates/ko/`, `en/`에 있습니다.

사람용 페이지에는 title, type, category, status, tags와 함께 `lang: ko` 또는 `lang: en`을 넣으세요. 두 언어 모두 폴더 이름은 한국어로 유지할 수 있습니다. 페이지를 추가할 때 해당 언어 template을 사용하세요.

```bash
export WIKI_PATH='<WIKI_ROOT>'
agent-context-substrate lint-wiki --project-root '<PROJECT_ROOT>' --report-id wiki-lint
```

PowerShell에서는 `export` 대신 `$env:WIKI_PATH = $AcsWiki`를 사용하세요. Lint는 report를 쓰며 페이지를 고치지 않습니다. `--semantic`은 semantic artifact 점검을 포함하고, `--fail-on-issues`는 문제가 있을 때 0이 아닌 exit code를 반환합니다.

## 8. 진단 및 개인정보 보호

| 증상 | 확인 / 다음 조치 |
| --- | --- |
| Hermes `/harness`가 degraded | 경로/import 오류를 확인하고 ACS 환경에서 `doctor` 실행 |
| Hermes 설정이 이전 값 | 변경 후 gateway/프로세스 재시작 |
| Hermes 자동 finalize가 건너뛰어짐 | Source, 메시지 수, skip pattern, 정책 확인 |
| Codex Stop hook 결과가 없음 | Windows 가이드에서 설치, 신뢰, runtime, `workspace_scope`, `codex-status`의 queue/worker 상태 확인 |
| Codex job이 `retry` 또는 `dead_letter` | `codex-jobs list --status dead_letter`, 원인 수정 후 `codex-jobs retry --job-id <ID>` |
| Packet이 reused | Ledger와 필수 artifact 확인. 정상 재사용일 수 있음 |
| 검색 결과가 없음 | Project/wiki root가 일치하고 원본이 finalize로 export되었는지 확인 |
| Claim 추출 입력이 없음 | 먼저 V2 summary 생성. Legacy packet만으로는 부족 |
| Lint 언어/링크 오류 | Frontmatter 또는 링크 대상을 고치고 lint 재실행 |

원본 DB, rollout, export, summary, provenance, 설치된 로컬 설정에는 메시지, 비밀정보, 코드, 개인정보, 기기 경로가 들어갈 수 있습니다. 비공개로 보관하고 공유 전에 변경 사항을 확인하세요. 선택한 LLM/custom summary는 필터링한 근거를 설정된 provider나 process로 보낼 수 있습니다. Redaction이 모든 민감정보 제거를 보장하지는 않습니다.

유지 관리와 공개 배포 점검은 [Operations](./OPERATIONS.md), [Release checklist](./RELEASE_CHECKLIST.md)를 참고하세요. 설치 상태, CLI help, artifact 점검은 서로 다른 근거를 제공합니다. 어느 하나만으로 GUI hook 실행 성공을 증명할 수는 없습니다.
