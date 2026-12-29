# Agent Context Substrate 파이프라인 / Runtime architecture

이 문서는 실행 경로, 기본값, 산출물과 각 자료의 출처를 설명합니다. 기존 다이어그램 이후에 추가된 세션 복구, 검색과 프로젝트 전환 경로는 아래 모듈 표에서 확인하세요. 설계 목표와 현재 구현을 구분하며 라이브 설치나 테스트 성공을 보증하지 않습니다. 사용 절차는 [한국어 가이드](USER_GUIDE.md)와 [English guide](USER_GUIDE.en.md)를 참고하세요.

## 1. 아키텍처와 게시 다이어그램

기본 경로는 heuristic 요약으로 세션을 복구 가능한 packet으로 만드는 것입니다. 생성 데이터는 artifact project root의 `data/`에 저장합니다. Hermes와 독립 실행의 기본 설정은 위키에 직접 쓰지 않습니다. [새 Codex 설치](../src/agent_context_substrate/codex_setup.py)는 자동 요약과 위키 쓰기를 사용하며, 쓰기 승인과 안전 검사를 통과해야 게시합니다.

```text
Hermes state.db -> SessionStore -> SessionBundle ─┐
                                               ├-> heuristic MicroSummary / UnitSummary
Codex SQLite + rollout JSONL -> SessionBundle ───┤   -> ContextPacket JSON / Markdown
Claude Code transcript JSONL -> SessionBundle ───┘
                                                   -> wiki + artifact graph lint
                                                   -> ledger -> RecoveryBrief + quality_gate

Hermes / core opt-in V2:
SessionBundle -> evidence -> summarizer backend -> lint / fallback
             -> V2 micro / unit summaries -> optional judge report
             -> structured atoms -> claim-based promotion candidates
             -> wiki patch proposal -> dry-run -> explicit --apply

Codex / Claude Code Stop hook -> durable SQLite queue -> singleton worker -> finalize
  (Codex defaults add: codex-cli summary -> atoms -> flexible wiki patch
   -> write judge -> guarded transaction or review artifact)

Request time: knowledge / recovery / graph search -> expand-hit -> provenance
```

현재 기본 builders는 세션마다 micro 1개와 unit 1개를 만듭니다. 여러 micro/unit을 지원하는 모델이 있다고 해서 자동으로 계층형 분할을 수행하는 것은 아닙니다.

[게시 아키텍처 다이어그램](https://jjuck.github.io/agent-context-substrate/site/)은 `ea83152` 기준의 설명용 스냅샷입니다. 실제 게시 파일은 `docs/site/index.html`, 미리보기는 `docs/site/preview.png`, Pages root의 `docs/index.html`은 `site/` redirect입니다. README의 다이어그램 링크도 같은 Pages URL을 사용합니다. 정적 사이트는 ACS 실행 데이터나 wiki의 저장소가 아니며 CLI/소스가 동작과 기본값의 근거입니다.

## 2. 모듈 경계

| 경계 | 소스 | 책임 |
| --- | --- | --- |
| Hermes 입력 | [`session_store.py`](../src/agent_context_substrate/session_store.py), [`raw_extract.py`](../src/agent_context_substrate/raw_extract.py) | DB 조회, raw JSON export, typed bundle 변환 |
| Codex 입력 | [`codex_source.py`](../src/agent_context_substrate/codex_source.py) | read-only SQLite discovery, rollout 필터링과 bundle 변환 |
| Claude Code 입력 | Claude adapter 모듈과 plugin Stop hook ([설치](CLAUDE_CODE_SETUP.ko.md)) | hook의 `transcript_path` JSONL을 bundle로 변환, 별도 durable queue |
| 공통 모델 | [`session_bundle.py`](../src/agent_context_substrate/session_bundle.py), [`models.py`](../src/agent_context_substrate/models.py) | typed 세션 경계, artifact serialization, raw pointers |
| 기본 packet | [`packet_builder.py`](../src/agent_context_substrate/packet_builder.py), [`summarizer.py`](../src/agent_context_substrate/summarizer.py), [`context_packet.py`](../src/agent_context_substrate/context_packet.py) | heuristic 추출, packet 구성/export |
| V2 | [`summary_pipeline.py`](../src/agent_context_substrate/summary_pipeline.py), [`evidence.py`](../src/agent_context_substrate/evidence.py), [`summarizer_backends.py`](../src/agent_context_substrate/summarizer_backends.py) | evidence, backend, cache, invariant 검사와 export |
| LLM 연결 | [`agent_llm_router.py`](../src/agent_context_substrate/agent_llm_router.py) | host router/Hermes auxiliary client 연결; provider SDK를 core에서 요구하지 않음 |
| 검토와 쓰기 | [`artifact_pipeline.py`](../src/agent_context_substrate/artifact_pipeline.py), [`atoms.py`](../src/agent_context_substrate/atoms.py), [`promotions.py`](../src/agent_context_substrate/promotions.py), [`wiki_patches.py`](../src/agent_context_substrate/wiki_patches.py) | atoms, 후보, proposal, 제한된 apply와 기록 |
| finalize | [`integration.py`](../src/agent_context_substrate/integration.py), [`codex_integration.py`](../src/agent_context_substrate/codex_integration.py) | host별 orchestration; 기능 범위는 서로 다름 |
| 복구/기록 | [`recovery.py`](../src/agent_context_substrate/recovery.py), [`ledger.py`](../src/agent_context_substrate/ledger.py) | compact brief, 품질 이슈, completed/failed 기록 |
| 검색 | [`retrieval.py`](../src/agent_context_substrate/retrieval.py), `retrieval_*.py`, [`topic_map.py`](../src/agent_context_substrate/topic_map.py) | lexical ranking, source loading, hit ID/확장, graph |
| 세션 시작 | [`session_start.py`](../src/agent_context_substrate/session_start.py), [`session_context.py`](../src/agent_context_substrate/commands/session_context.py) | 작업 폴더와 하위 폴더의 최근 복구 요약 선택 및 미리보기 |
| 대화 근거 | [`conversation_index.py`](../src/agent_context_substrate/conversation_index.py), [`evidence_scope.py`](../src/agent_context_substrate/evidence_scope.py), [`workspace_evidence.py`](../src/agent_context_substrate/workspace_evidence.py) | 요청별 근거와 시점 확인, `--workspace`로 기록된 작업 폴더 한 곳에 한정 |
| 프로젝트 전환 | [`migration_route.py`](../src/agent_context_substrate/migration_route.py), [검색 처리](../src/agent_context_substrate/commands/codex.py) | [검토한 전환](MIGRATION.ko.md)을 `search-knowledge --rollout-project`에서 선택 |
| 로컬 조회 | [`ui.py`](../src/agent_context_substrate/ui.py), [`ui_safe.py`](../src/agent_context_substrate/ui_safe.py) | [읽기 전용 화면](LOCAL_UI.ko.md)과 원문 접근 제한 |
| 검사 | [`lint.py`](../src/agent_context_substrate/lint.py), [`summary_lint.py`](../src/agent_context_substrate/summary_lint.py), [`semantic_lint.py`](../src/agent_context_substrate/semantic_lint.py), [`summary_judge.py`](../src/agent_context_substrate/summary_judge.py) | wiki/artifact lint, V2 acceptance, promotion consistency, 선택적 평가 |

## 3. Hermes, Codex, Claude Code finalize

| 항목 | Hermes | Codex |
| --- | --- | --- |
| 진입점 | user plugin `on_session_finalize`, `run_session_finalize_pipeline(...)` | Stop hook → durable queue(`hook-enqueue`) → singleton `codex-worker`; 수동 `codex-finalize`; `codex-watch`는 복구/backfill |
| 기본 산출물 | raw, heuristic packet, lint, recovery, ledger | 동일한 종류에 더해 `summary_mode=auto`(격리된 `codex exec`, heuristic fallback) V2 summary, atoms, flexible wiki proposal과 judge decision |
| wiki promotion | `packet-only` 기본; 명시적 `full` 지원 | 새 설치 기본 `wiki_auto_mode=apply-flexible`; judge가 승인하고 mechanical gate를 통과할 때만 쓰기, 아니면 review artifact |
| V2 | 기본 미생성; `summary_mode` 지정 시 생성 | `summary_mode=auto`/`codex-cli`/heuristic |
| Summary Judge | `off` 기본; V2와 함께 `hybrid` opt-in | 별도의 wiki write judge(`wiki_write_judge_mode=auto`)가 candidate ID를 선택 |
| 중복 처리 | completed artifact 존재와 promotion/summary/judge mode 일치 시 재사용 | queue는 thread별 latest-wins; worker가 처리 전과 wiki 쓰기 전 rollout fingerprint 확인; watcher는 rollout fingerprint 사용 |
| 실패 처리 | failed ledger, 기본 retry budget 3; 예외 전파 | queue backoff `retry` → `dead_letter`(`codex-jobs list/retry`); lock 경합은 attempt를 소비하지 않고 defer; hook 오류는 대화 종료를 막지 않음 |

LLM 요약의 파일 목록은 대화 본문과 대조합니다. 본문에 없는 파일은 목록에서만 빼고, 대화에 없는 message ID를 근거로 든 결정·주장·할 일은 그 항목만 빼고, 검색용 요약에 핵심어가 없으면 덧붙입니다. 지어낸 파일이 요약 문장에도 나오면 요약 전체를 버리고 heuristic으로 대체합니다.

Claude Code는 Codex와 같은 enqueue/worker 모델을 `data/index/claude_jobs.sqlite3`와 `claude-*` 명령으로 제공하며 Codex와 finalize lock을 공유합니다.

두 finalize 경로는 기본 artifact paths를 ledger에 기록한 뒤 recovery를 만들고 recovery path를 포함해 다시 기록합니다. `completed`는 lint 이슈가 없거나 recovery 품질이 좋다는 뜻이 아닙니다. 실패 시 partial artifact가 남을 수 있습니다.

### Hermes control gates

[`user_plugin/config.py`](../src/agent_context_substrate/assets/user_plugin/agent_context_substrate/config.py)와 [`runtime.py`](../src/agent_context_substrate/assets/user_plugin/agent_context_substrate/runtime.py)의 기본 정책:

- `AGENT_CONTEXT_SUBSTRATE_AUTO_FINALIZE=true`: 자동 finalize 활성화. session ID가 없으면 무시합니다.
- `AGENT_CONTEXT_SUBSTRATE_MIN_MESSAGE_COUNT=3`: 최소 메시지 수.
- `AGENT_CONTEXT_SUBSTRATE_ALLOWED_SOURCES=telegram,cli`: raw bundle source 허용 목록.
- `AGENT_CONTEXT_SUBSTRATE_SKIP_TITLE_PATTERNS`: 기본 빈 목록; regex로 제목 제외.
- `AGENT_CONTEXT_SUBSTRATE_GATEWAY_POLICY=trigger-only`: gateway는 세션 경계 trigger라는 설정입니다. hook platform과 raw source는 다르며 실제 eligibility는 source/message/title 검사로 결정합니다.
- `AGENT_CONTEXT_SUBSTRATE_PROMOTION_MODE=packet-only`, `AGENT_CONTEXT_SUBSTRATE_SUMMARY_MODE` 빈 값, `AGENT_CONTEXT_SUBSTRATE_SUMMARY_CACHE=false`, `AGENT_CONTEXT_SUBSTRATE_SUMMARY_JUDGE_MODE=off`.

자동 hook policy와 직접 Python finalize API는 별개입니다. `run_session_finalize_pipeline(...)` 자체가 hook eligibility 검사를 대신하지 않습니다.

### Codex control gates와 한계

[`codex_hook.py`](../src/agent_context_substrate/codex_hook.py)는 `Stop`, `session_id`, 유효한 plugin `local_config.json`, `project_root`와 `wiki_root`를 요구합니다. 새 설치의 기본값 `workspace_scope=all`은 모든 작업 폴더를 허용합니다. `restricted`에서는 `project_root`, `allowed_workspace_roots`와 각 하위 폴더만 허용합니다. Stop 작업 폴더와 선택한 원본의 세션 ID·작업 폴더를 확인하고, 대화에 기록된 턴의 작업 폴더가 범위를 벗어나면 원문 내보내기를 건너뜁니다. 설치와 hook trust는 host의 별도 조건입니다(**Codex app -> Settings -> Hooks**가 우선, CLI /hooks는 대체). Stop trigger는 하나만 활성입니다. 기본은 bundled plugin hook이고 `--install-user-hook`은 `~/.codex/hooks.json`으로 전환하며 bundled hook을 끕니다. `codex-status`의 hook 파일 확인만으로 실제 Stop 실행을 검증할 수 없습니다.

`hook-enqueue`에서 hook은 rollout fingerprint와 config digest를 `data/index/codex_jobs.sqlite3`에 commit하고 singleton worker를 시작한 뒤 반환합니다. Worker는 newest runnable job을 lease하고 global finalize/wiki lock 아래에서 pipeline을 실행하며, wiki 쓰기 직전 fingerprint가 바뀌었으면 stale apply 대신 최신 generation을 다시 enqueue합니다. 실패는 backoff `retry`, 소진되면 `dead_letter`이며 설치는 과거 rollout을 backfill하지 않습니다. Worker는 read-only sandbox, `approval_policy=never`, hook 비활성 상태의 `codex exec`를 사용합니다. 오류/timeout도 hook은 `continue: true`로 반환합니다.

Watcher 기본값은 interval 15초, idle 90초입니다. `rollout_path`, `mtime_ns`, `size` fingerprint가 바뀌고 idle 조건을 만족하면 처리합니다. idle은 세션 종료의 증거가 아닙니다. watcher는 queue worker가 아니라 명시적 복구/backfill 도구이며 Hermes의 source/message/title eligibility gate도 없습니다. 직접 `codex-finalize`도 hook gate를 거치지 않습니다. fallback 범위는 선택한 Codex home의 discovery 결과입니다.

Codex 통합은 local session source와 non-MCP skill/hook입니다. Codex host LLM router, Hermes context-engine preload/compression 또는 request-time tool 등록을 이 adapter가 제공한다고 해석하면 안 됩니다.

## 4. 기본 heuristic과 opt-in V2

`build-context-packet`에서 `--summary-mode`를 생략하면 기존 heuristic `MicroSummary`, `UnitSummary`, `ContextPacket`만 만듭니다. `--summary-mode heuristic`은 V2 evidence/summary artifact를 추가 export하는 명시적 opt-in입니다. V2가 기존 packet을 대체하지는 않습니다.

| V2 mode | 실제 사용 조건 |
| --- | --- |
| `heuristic` | standalone CLI/core API에서 가능; 외부 LLM 호출 없음 |
| `custom-command` | `--summarizer-command` 필요; JSON stdin → strict JSON stdout, shell 없는 subprocess |
| `agent-llm` | injected host Agent LLM router 필요 |
| `hybrid` | heuristic evidence와 host Agent LLM router 사용 |

standalone CLI handler는 `agent-llm`/`hybrid`를 거절합니다. parser choices에 나타나는 것만으로 독립 CLI에서 실행 가능하다는 뜻은 아닙니다. Hermes plugin은 host/auxiliary router 연결을 시도합니다. model/budget은 routing hint이며 별도 provider 설정이나 키를 core에서 강제하지 않습니다.

V2 micro summary는 `recovery_summary`, `knowledge_summary`, `retrieval_summary`를 구분합니다. decisions/claims/action items에는 evidence-backed text를 사용합니다. metadata에는 mode, schema/prompt version, input hash, confidence와 fallback 정보를 기록합니다. backend의 parse/repair/lint/fallback 이후에도 `summary_pipeline.py`가 session ID, evidence와 micro/unit references를 검사하고 invariant 위반이면 export를 거절합니다. cache를 읽을 때도 검사합니다.

외부 summarizer 입력의 기본 safety는 redact on, 최대 24,000자, code snippets off, local path policy redact입니다. 이 설정은 외부 호출용 payload에 적용합니다. 로컬 raw/evidence/packet/cache 전체를 익명화하는 정책으로 간주하면 안 됩니다.

대화가 한 번에 보낼 크기(`llm_max_input_chars`)를 넘으면 `codex-cli`, `claude-cli`, `auto` 요약은 중간을 잘라 내지 않고 나눠 읽습니다([`long_conversation.py`](../src/agent_context_substrate/long_conversation.py)).

- 앞부분은 한도의 절반 크기씩 차례로 읽어 하나의 누적 메모(목표, 결정, 결과, 사실, 남은 일)로 합칩니다. 나중에 뒤집힌 내용은 마지막 상태만 남기고, 메모마다 근거 message ID를 붙입니다. 실제로 읽은 ID가 없는 메모는 버립니다.
- 최근 부분은 메모로 줄이지 않고 원문 그대로 최종 요약에 넣습니다.
- 메모는 `data/cache/conversation_notes/<session_id>.json`에 단계마다 저장합니다. 대화가 이어지거나 중간에 실패해도 이미 읽은 조각은 다시 보내지 않습니다. 이 파일은 지워도 다시 만들어집니다.
- 메모 단계가 실패하면 다른 LLM 실패와 같이 heuristic 요약으로 대체합니다. `custom-command`, `agent-llm`, `hybrid` 요약은 나눠 읽지 않습니다.

`summary_judge_mode=hybrid`는 선택적 평가 JSON을 생성하며 기본값은 `off`입니다. V2 없이 judge를 요청하면 거절됩니다. Judge는 mechanical lint와 summary/evidence, Hermes finalize에서는 recovery `quality_gate`도 입력으로 사용합니다. router 실패 시 mechanical verdict로 내려가며 summary를 고치거나 wiki patch를 적용하는 gate가 아닙니다.

## 5. Atoms → 검토 → wiki patch

`extract-atoms`는 V2 micro summary에서 **claim, decision, entity, concept, question**을 각각 JSONL로 export합니다. [`export_atoms(...)`](../src/agent_context_substrate/artifact_pipeline.py)와 CLI help가 다섯 종류를 구현합니다. 그러나 `propose-promotions`가 읽는 것은 **claim atoms만**입니다. 다른 atom 유형이 바로 promotion/patch 입력이 되는 것은 아닙니다.

모든 atom에는 식별·출처 필드가 붙습니다. `atom_id`는 packet 안의 순번이라 재요약하면 바뀌므로, 같은 의미를 가리키는 안정적 키로 `content_key`(atom 종류 + NFKC·소문자·공백 정규화 본문의 해시)를 씁니다. 정확히 일치할 때만 같은 키이며, 표현이 다른 문장은 유사도로 합치지 않습니다. `evidence_message_ids`는 항목 단위 근거 메시지(없으면 micro 범위)이고, `source_kind`는 그 메시지의 role 중 가장 강한 출처(`user` > `tool` > `assistant`, 원본을 못 찾으면 `unknown`)입니다. role은 Codex/Claude raw export(`data/exports/raw/`) 또는 Hermes `state.db`에서 읽습니다. 이 필드가 없는 기존 JSONL도 그대로 읽힙니다.

### Atom 정정 원장 (`atom-revisions`)

claim/decision atom의 정정은 추가만 하는 원장 `data/atoms/lifecycle.jsonl`에 기록하고, 현재 상태는 `data/atoms/state.json`으로 다시 계산합니다(`atom-revisions state`). 추출된 atom JSONL과 원본 세션은 바꾸지 않습니다.

- `propose --kind revise|retract|tombstone --target <content_key|atom_id> --evidence <ref> --event-time <ISO> --reason <text>`: 근거 ref가 하나 이상 필요하고, 대상은 이 프로젝트의 atom이어야 합니다. 같은 내용의 제안은 다시 기록되지 않습니다. `event_time`(원본에서 일어난 시각)과 `ingested_at`(기록 시각)을 따로 저장합니다.
- 제안만으로는 아무것도 바뀌지 않습니다. `approve`/`reject`로 검토하며, 승인은 검토 순서대로 적용됩니다.
- 승인 시점에 대상의 revision이 제안의 `base_revision`과 다르면 `conflict`, 대상이 이미 더 최근 근거를 반영했으면 `stale`로 남고 적용되지 않습니다. 오래된 근거를 늦게 처리해도 승인된 정정을 되돌리지 못합니다.
- decision 정정은 근거의 `source_kind`가 `user` 또는 `tool`이어야 승인됩니다. assistant 발화만 근거면 `--allow-weak-evidence`로 명시해야 합니다.
- 상태: atom은 `active`/`superseded`/`retracted`/`tombstoned`, 사건은 `proposed`/`approved`/`rejected`/`conflict`/`stale`. `tombstoned`는 파생 지식에서 숨기는 것이며 원본 삭제가 아닙니다.
- 검색·promotion 연계: `search-knowledge`(knowledge/graph 모드)와 `propose-promotions`는 superseded/retracted/tombstoned atom을 기본으로 제외합니다. `--include-history`로 이력까지 보고, `--as-of <ISO>`로 그 시각까지 검토된 상태를 기준으로 봅니다.
- 이미 accepted/applied된 promotion의 claim이 정정되면, 승인 시 `data/promotions/atom-revisions.json`에 검토 후보가 생깁니다. wiki는 직접 바꾸지 않으며 `plan-wiki-patches --promotion-file data/promotions/atom-revisions.json` 이후 기존 검토·apply 경로를 거칩니다. 정정이 여러 번 이어지면(A→B→C) 후보는 현재 문장(C)을 제안하고, 더 이상 현재가 아닌 대기(pending) 후보는 `superseded`로 바뀝니다. 더 새로운 사건으로 퇴역(tombstone 등)한 문장을 오래된 정정이 되살리려 하면 `stale`로 처리됩니다. 이미 반영된 정정의 결과 문장이 나중에 철회·tombstone되면 새 검토 후보가 생기고, `superseded` 후보는 기본 검색에서 빠집니다(`--include-history`로 포함). 원장에만 있는 대체 문장(추출된 atom이 없는 경우)은 topic map에 `<kind>-revision:<event_id>` 노드로 들어가 검색됩니다. 제안 시점의 대상 문장을 원장에 함께 저장하므로, 패킷을 다시 추출해 원래 atom 행이 바뀌어도 승인된 정정은 유지됩니다.
- `lint-promotions`는 적용되지 않은 승인(`atom_revision_conflict`/`atom_revision_stale`), 약한 근거로 강제 승인된 decision(`atom_revision_weak_decision`), 14일 넘게 대기 중인 제안(`atom_revision_backlog`)을 경고합니다.

후보 생성과 patch 계획은 project artifact만 쓰며 wiki를 수정하지 않습니다. `review-promotion`의 accept/reject/supersede/apply는 후보 상태 기록입니다. `apply` 상태 기록과 실제 wiki 쓰기는 별개입니다. 후보 accepted 상태가 모든 patch apply의 필수 승인 gate라고 가정하면 안 됩니다.

`apply-wiki-patch`는 `--apply`가 없으면 dry-run입니다. 지원 write operations는 `create_page`, `insert_claim_block`, `append_section`, `append_managed_section`입니다. proposed operation status, 안전한 wiki target, 지원 operation, create/managed-block conflict를 검사합니다. `add_link`, `mark_stale` 등 지원 밖 operation은 skip합니다. skipped reasons를 확인해야 합니다. 수동 `apply-wiki-patch --apply`와 자동 flexible apply의 non-dry-run은 recoverable transaction 안에서 실행됩니다(page, index, log, promotion 상태, applied log를 snapshot하고 `prepared` → `committed`, 일반 실패는 snapshot 복원 후 `rolled_back`, 중단된 `prepared`는 다음 apply 전에 복구).

실제 적용된 operation은 `applied.jsonl`에 기록하고 promotion 후보 상태를 갱신합니다. Seed page 생성은 언어별 curated template renderer가 아니므로 human-facing wiki의 `lang`, navigation, provenance 요구사항은 별도 lint/review 대상입니다.

명시적 `promotion_mode="full"`, `promote-packet-query`, `promote-packet-plan`, `promote-unit-concept`, `promote-unit-architecture`, `run-e2e-pipeline`은 legacy wiki write 경로입니다. `queries/`, `concepts/`, `plans/`, `architectures/`와 index/log/backlinks를 사용합니다. review-first patch 경로와 혼동하지 마세요. `draft`/`curated` finalize modes는 현재 허용되지 않습니다.

## 6. 데이터 경로와 provenance

### Root 해석

| 설정 면 | 실제 기본값과 우선순위 |
| --- | --- |
| core `HarnessPaths` home | 명시적 `home_dir` → `HOME` → OS home expansion |
| Hermes home | 명시적 `hermes_home` → `HERMES_HOME` → `<home>/.hermes`; DB는 `state.db` |
| core wiki root | 명시적 `wiki_root` → `WIKI_PATH` → `<home>/wiki` |
| CLI project root | `--project-root` → 실행 시 current directory |
| Hermes packaged plugin | project/wiki 환경 변수 → installer local config → `~/.hermes/agent-context-substrate`, `~/LLM Wiki` |
| Hermes context engine | 환경 변수/local config 사용; wiki는 `WIKI_PATH`도 참조; fallback `~/LLM Wiki` |
| Codex home | 명시적 `--codex-home` → `CODEX_HOME` → `(HOME 또는 Path.home())/.codex` |
| Codex setup/doctor wiki | 명시적 root → `AGENT_CONTEXT_SUBSTRATE_WIKI_ROOT` → `WIKI_PATH` → 설치된 `local_config.json["wiki_root"]` → 기본 template `%USERPROFILE%\Documents\LLM Wiki` |
| Codex watch/search/expand CLI wiki | 명시적 `--wiki-root` → `WIKI_PATH` → `Path.home()/LLM Wiki` |
| Codex finalize wiki | `--wiki-root` 필수; hook은 local config 값을 전달 |

설정 면마다 wiki 기본값이 다릅니다. 자동 hook과 수동 CLI가 같은 root를 쓰도록 explicit roots/local config를 확인하세요. source checkout과 artifact project root는 목적이 다르며 이 문서가 checkout 위치를 변경하지는 않습니다.

### 산출물

아래 경로는 artifact project root 기준입니다. 해당 단계의 실행이 필요하며 기본 finalize가 전부 만들지는 않습니다.

| 산출물 | 경로 | 생성 단계 |
| --- | --- | --- |
| Hermes raw | `data/exports/<session_id>.json` | extract / packet / Hermes finalize |
| Codex raw | `data/exports/raw/codex/<thread_id>.json` | Codex finalize/watch |
| ContextPacket | `data/exports/context_packets/<packet_id>.json`, `.md` | packet / finalize |
| wiki + artifact lint | `data/exports/lint/<report_id>.json`, `.md` | lint / finalize |
| RecoveryBrief | `data/exports/recovery/<session_id>.json` | finalize; Codex session ID는 thread ID |
| SessionLedger | `data/index/session_ledger.json` | finalize |
| watcher state | `data/index/codex_watcher_state.json` | watch / 성공한 Stop hook |
| durable queue / worker 상태 | `data/index/codex_jobs.sqlite3`, `codex_worker_status.json`, `codex_hook_events.jsonl`; Claude는 `claude_jobs.sqlite3` | Stop hook / worker |
| wiki decision / transaction | `data/wiki_decisions/<packet_id>.json`, `data/wiki_patches/transactions/<proposal_id>.json` | judge-gated flexible apply |
| V2 evidence | `data/exports/evidence/<session_id>/<micro_id>.json` | V2 opt-in |
| V2 summaries | `data/exports/summaries/<packet_id>-micro-v2.json`, `<packet_id>-unit-v2.json` | V2 opt-in |
| summary cache | `data/cache/summaries/<cache_key>.json` | cache on |
| judge verdict | `data/exports/evals/<packet_id>-summary-judge.json` | judge opt-in |
| atoms | `data/atoms/claims.jsonl`, `decisions.jsonl`, `entities.jsonl`, `concepts.jsonl`, `questions.jsonl` | extract-atoms |
| atom lifecycle | `data/atoms/lifecycle.jsonl`(원장), `data/atoms/state.json`(재계산 가능한 현재 상태) | atom-revisions |
| promotion candidates | `data/promotions/<packet_id>.json`, `.md` | propose-promotions |
| wiki patch proposal | `data/wiki_patches/<packet_id>.json`, `.md` | plan-wiki-patches |
| applied patch log | `data/wiki_patches/applied.jsonl` | 실제 적용된 operation |
| semantic lint | `data/lint/<report_id>.json`, `.md` | lint-promotions |
| topic map | `data/index/<report_id>.json`, `.md` | build-topic-map |

`RawSessionReference`가 source, session/thread ID, message IDs와 timestamps/title을 보존합니다. source refs는 `hermes-session:<id>#messages=...` 또는 `codex-thread:<id>#messages=...`입니다. Hermes message IDs는 DB ID이고 Codex message IDs는 rollout의 **1-based line numbers**입니다. Codex line numbers를 Hermes DB 조회에 사용하면 안 됩니다.

Codex SQLite는 `mode=ro`로 읽고 기본 discovery는 `state_5.sqlite`의 thread/rollout 정보를 사용합니다. DB discovery 결과가 없으면 `sessions/**/rollout-*.jsonl` glob으로 내려갑니다. user/assistant/function-call/function-output 이벤트를 변환하고 system/developer/reasoning/encrypted content를 제외합니다. 일반적인 secret/email 패턴을 가리고 tool output은 기본 12,000자로 제한합니다. 이 export는 원본 rollout의 완전한 복사본이 아닙니다.

Packet raw pointers → summary/evidence message IDs → atom source refs → promotion evidence → patch candidate/packet IDs가 추적 연결입니다. 원본 DB/rollout을 삭제하거나 수정하면 pointer가 있어도 원문을 재확인하지 못할 수 있습니다.

## 7. 검색, lint, recovery 품질

`search_knowledge(...)`와 `expand_hit(...)`는 read-only이며 vectorless retrieval입니다(lexical 점수 + 선택적 SQLite FTS5 인덱스). Hermes context engine은 `wiki_knowledge_search`/`wiki_knowledge_expand`를 노출하고 Codex는 `search-knowledge`/`expand-hit` CLI를 사용합니다.

| Mode | 입력 |
| --- | --- |
| `knowledge` | wiki Markdown, packet 내부 unit/micro summaries, atoms(claim/decision/concept/entity/question), topic map, promotion/patch/applied records |
| `recovery` | RecoveryBrief와 packet recovery 필드; source priority를 먼저 적용 |
| `graph` | 저장된 topic-map nodes/edges/paths; graph depth로 주변 연결 확장 |

Wiki 검색은 `_system/`, `90 보관/`, dot folders를 제외합니다. `include_raw`는 기본 false이며 현재 raw 검색은 Hermes `state.db` 메시지입니다. Codex raw export를 같은 옵션으로 검색하는 adapter는 없습니다. knowledge 모드는 `data/atoms/*.jsonl`을 직접 검색합니다. 같은 `content_key`(여러 세션에서 나온 같은 문장)의 atom은 hit 하나로 묶이고, provenance에 모든 atom id와 source ref가, snippet에 근거 미리보기와 등장 횟수가 붙습니다. 이미 atom hit로 답한 topic-map atom node는 knowledge 모드에서 반복하지 않습니다(graph 모드는 그대로). `expand-hit`는 atom 행 원문과 `source_refs`, `evidence_message_ids`, `source_kinds`를 돌려줍니다. 정정으로 비활성화된 atom은 검색·promotion 결과에서 기본 제외됩니다(`--include-history`로 포함).

### TopicMap typed edge (`topic_map_v2`)

`build-topic-map`은 구조 edge(`contains_claim`, `supported_by`, `promoted_as` 등) 외에 atom 사이의 의미 관계를 typed edge로 기록합니다.

| Edge | 출처 | `basis` |
| --- | --- | --- |
| `supports`, `contradicts`, `supersedes` | claim/decision 행의 같은 이름 목록(`superseded_by`는 방향을 뒤집어 `supersedes`) | `inferred` |
| `supersedes` | 정정 원장에서 승인된 `revise`; `event_id`, `evidence_refs` 포함. 새 문장에 해당하는 atom이 아직 없으면 `<kind>-revision:<event_id>` 노드를 만듭니다 | `evidence` |
| `derived_from` | wiki 페이지 → claim. applied patch → promotion → claim 경로로 연결 | `evidence` |

- 모든 edge에는 `basis`(`evidence`: 기록·원장으로 확인됨, `inferred`: 추출기 판단)와 `status`(`active`, 또는 정정으로 비활성화된 atom에 닿으면 `historical`)가 붙습니다. claim/decision 노드에는 원장 기준 `lifecycle_status`, `content_key`, `revision`이 붙습니다. 존재하지 않는 atom을 가리키는 관계는 버립니다.
- `search-knowledge --mode graph`의 필터: `--edge-type`(반복 가능), `--direction both|out|in`, `--hub-limit`(edge가 이보다 많은 노드는 반환하되 그 너머로 확장하지 않음, 기본 50), `--graph-budget`(이웃 확장으로 추가하는 hit 상한, 기본 200). `historical` edge는 `--include-history`일 때만 따라갑니다. 경로는 이미 지난 노드를 다시 방문하지 않아 순환하지 않습니다.
- 호환성: `topic_map_v1` 파일(edge `metadata` 없음)도 그대로 검색되며, `basis`가 없으면 `evidence`, `status`가 없으면 `active`로 읽습니다. `build-topic-map`을 다시 실행하면 v2로 갱신됩니다.

### 원본 대화 검색 (`recall`)

요약에는 대화의 일부만 남으므로, 원본 대화도 바로 검색합니다.

```powershell
agent-context-substrate recall "핵심 단어"
agent-context-substrate recall "운영 CLI 최신 지연은 몇 ms?"
agent-context-substrate recall "운영 CLI 지연" --include-history --per-session 5 --limit 10
agent-context-substrate recall --open REF
```

- 어느 폴더에서든 동작합니다. 현재 폴더에 ACS 자료가 없으면 `setup-claude`/`setup-codex` 설정의 `project_root`와 `wiki_root`를 씁니다. `search-knowledge`와 `expand-hit`도 같습니다.
- 대상은 finalize를 마친 Codex, Claude Code, Hermes 대화에서 사람과 에이전트가 쓴 글입니다. 도구 출력과 자동 주입된 글은 뺍니다. 결과에서 비밀번호·토큰 같은 값과 이메일은 가립니다.
- `data/index/conversations.sqlite`에 약 1,200자 단위로 색인합니다. v17 첫 검색에서는 이전 파생 색인을 다시 만들고 이후에는 바뀐 대화만 갱신합니다. 원문 메시지와 요청의 번호를 따로 저장합니다. 시각은 원문의 시간대와 초·밀리초 단위를 반영하며 가져온 날짜를 최신성 판단에 쓰지 않습니다. 수치가 없는 명시적 폐기 기록도 후보에 남겨 과거 수치만 반환하는 경우를 줄입니다.
- 파일이 교체되거나 시각·크기·식별 정보가 바뀌면 압축 해제한 원문의 지문을 대조합니다. 압축 형태만 바뀌었으면 구절을 다시 쓰지 않습니다. 파일의 모든 상태 정보까지 동일하게 복원한 편집은 빠른 검사로 판별하지 못할 수 있습니다.
- 색인 잠금으로 최신 자료를 확인할 수 없거나 조회 도중 선택된 원문이나 원장이 바뀌면 이번 결과를 비웁니다. 수집이 끝난 뒤 다시 검색하세요. 원문·원장·색인 세 파일에 하나의 트랜잭션을 걸 수 없으므로 검색과 동시에 진행된 모든 변경을 검출한다고 보장할 수는 없습니다.
- 같은 요청이 다시 오거나 서로 다른 요청의 답변이 같아도 각 원문과 요청의 연결을 보존합니다. 이전 색인에서 보이던 구절은 기존 번호를 씁니다. 중복 제거로 생략됐던 구절은 2³² 이상의 별도 번호를 씁니다. 번호 차이로 앞뒤 순서를 계산하지 않고 실제 대화 순서로 이웃을 찾습니다. 위키용 자료의 중복 제거는 유지합니다.
- 같은 세션에서 역할·요청·본문이 모두 같으면 검색 후보 한 자리만 씁니다. 현재 값과 최초 값을 물으면 각각 마지막·첫 기록을 구분하고, 특정 원문이 철회된 경우 같은 답변의 다른 유효한 출처를 확인합니다.
- 시각이 같거나 누락된 경우에는 같은 대화의 발화 순서로 명시적 정정을 판단합니다. 다른 세션의 결론을 대체하려면 기록 시각이 필요합니다. 시각이 없는 원문을 정렬할 때는 앞서 확인한 시각을 참고하되 해당 발화의 작성 시각으로 표시하지 않습니다.
- 대화 제목에 프로젝트명이 없어도 질문의 명칭과 수집 당시 작업 폴더의 마지막 이름을 대조합니다. 새 패킷과 대화 색인에는 대조용 해시를 저장합니다. 이름을 추측해 대조할 수 있으므로 이 값도 공개하지 마세요. 이전 패킷은 원장과 세션 ID가 일치할 때만 원문 머리말에서 폴더를 확인합니다.
- 세션 내보내기가 64개 이하인 작은 자료에서는 원문 머리말을 확인해 추가 단서를 찾습니다. 구분자로 나뉜 영문 폴더명의 첫 단어는 같은 경로의 활성 세션 둘 이상에서 확인하고, 작업 폴더가 여럿이거나 다른 폴더에서 직접 언급한 근거가 있으면 약칭으로 한 곳을 선택하지 않습니다. 한글 이름은 같은 폴더의 서로 다른 제목 두 개 이상이 그 이름으로 시작할 때만 사용합니다. 이 확인은 검색 한 번에만 적용하며 별칭을 등록하지 않습니다.
- 한영 표현이 다른 질문에서는 요청과 답변에서 주제 단서를 대조합니다. 한글 제목을 통해 서류의 위치를 찾을 때는 실제로 놓인 곳과 작성 상태까지, 오류 기호를 찾을 때는 오류가 발생한 문맥까지 확인합니다. 숫자나 장비, 환경이 다른 기록은 합치지 않습니다.
- 설정 변경과 이전 가설의 명시적인 철회는 같은 대상과 환경의 원문 시간으로 판별합니다. 자료에 있는 옛 가설을 알고 싶으면 `--include-history`를 사용합니다. 본문에 답이 있는 경우 세션 ID, 자동 안내, 복사된 질문에만 남은 단어로 묶음 요약을 추가하지 않습니다. 최근 요청별 요약에 없는 과거 사실과 ID를 직접 지정한 검색은 별도로 유지합니다.
- 같은 이름의 폴더가 여럿이면 이름만으로 프로젝트를 구별할 수 없습니다. 세션 간 정정은 원장과 ID를 확인한 뒤 원문 머리말의 전체 작업 경로를 해당 검색 중에만 대조합니다. 작업 경로가 없는 구형 원문의 수치는 본문에 같은 대상이 명시된 경우에 한해 비교합니다. 특정 프로젝트로 제한해야 할 때는 [프로젝트별 검색](MEMORY_POINTERS.ko.md)을 사용하세요. 폴더 이름을 대조해도 훅 수집 범위는 변경되지 않습니다.
- 요약과 모델 입력은 기본적으로 로컬 절대 경로와 네트워크 공유 경로를 가립니다. 로컬 대화 검색은 원문에 적힌 경로를 보여 줄 수 있습니다. 외부에 전달하기 전에 경로와 개인정보를 확인하세요.
- 수량 표지는 수치 단위와 작은 수의 한영 표기를 기준으로 검색 후보를 좁힙니다. 결과를 보여 주기 전에 해당 문장의 기기·환경·시점과 정정 여부를 확인합니다. 저장된 링크를 열 때 요청과 답변의 지문이 달라졌으면 다시 검색해야 합니다. [검색 검증 결과](QUALITY_VALIDATION.ko.md)에서 문항별 분모와 한계를 확인할 수 있습니다.
- 기본값은 전체 5개 중 세션당 최대 2개입니다. 질문 하나에 비슷한 점수의 답변이 여러 개면 서로 다른 요청을 우선합니다. 긴 세션은 `--per-session 5`로 더 살펴볼 수 있습니다. 전체 결과 수는 `--limit`을 따릅니다. 범위를 넓히면 덜 관련된 구절도 함께 나올 수 있습니다.
- `--include-history`는 대화 검색에서 같은 대상의 이전 측정값도 남깁니다. `--open`에서 `<- match`가 붙은 구절과 해당 요청을 먼저 확인하세요. 주변의 다른 요청에는 `other request` 표시가 붙습니다.
- `search-knowledge --mode conversation`은 같은 검색을 JSON 등 기존 형식으로 돌려줍니다.
- Claude Code의 SessionStart 훅은 과거 작업이 언급되면 먼저 `recall`을 쓰라는 짧은 안내를 넣습니다. `"session_start_search_hint": false`로 끕니다. [Codex 시작 훅](CODEX_CLI_SMOKE.ko.md)은 별도 등록과 명시적 활성화가 필요하고 검색 안내는 기본으로 꺼져 있습니다.

### 같은 이름의 작업 폴더 구분

`--project-root`는 ACS가 자료를 보관하는 위치입니다. `--workspace`에는 **대화 당시 실제 작업한 절대 경로**를 지정합니다. 폴더를 열거나 새 대화를 수집하지 않습니다. 현재 폴더에서 실행하는 예입니다.

```powershell
$workspace = (Get-Location).Path
agent-context-substrate recall "지난번 훅 오류 해결됐어?" --workspace $workspace
agent-context-substrate recall --open "SESSION#NUMBER" --workspace $workspace
agent-context-substrate search-knowledge --query "실제 앱 수집 상태" --workspace $workspace --json
agent-context-substrate expand-hit --hit-id "HIT_ID" --workspace $workspace --json
```

- 폴더 이름이 같아도 전체 경로가 다르거나 하위 폴더라면 제외합니다. Windows 드라이브 및 UNC 공유 경로는 대소문자와 확장 경로 표기를 정규화합니다. POSIX 경로는 대소문자를 구분합니다. 저장된 위치가 없거나 확인할 수 없으면 다른 폴더로 검색을 넓히지 않습니다.
- `recall`과 `search-knowledge --mode conversation`은 완료된 세션의 원문 헤더와 세션 ID를 검사하고 검색 후보 수를 제한하기 전에 해당 세션만 추립니다. 선택된 세션의 원문 지문도 색인과 대조합니다. 공용 색인은 유지됩니다. 다른 폴더의 결과를 제한하는 기능이며 OS 접근 권한이나 훅 설정을 바꾸지 않습니다.
- `search-knowledge`의 기본 지식 모드에서는 요청별 요약을 원문에서 다시 추출해 저장본과 일치하는지 확인합니다. 이 과정은 로컬에서 실행하며 데이터와 모델 설정은 바꾸지 않습니다. 재검증 비용이 추가됩니다. 요약에 없는 초기 대화나 최근 48개 요청 구간을 벗어난 근거는 대화 모드에서 찾으세요.
- 범위를 지정하면 위키, 여러 요청을 합친 요약, 전체 지식 색인, 모델·파일을 이용한 질의 확장은 사용하지 않습니다. 검색 백엔드에 관계없이 지식 모드는 검증된 요청별 자료만 사용합니다. `--include-raw`, 그래프·복구 모드, `--memory-project`, `--rollout-project`와 함께 사용할 수 없습니다.
- `--workspace` 검색에서 받은 `hit_id`는 열 때도 작업 폴더를 지정합니다. 숫자 위치를 사용하는 기존 `recall --open` 참조는 폴더를 내장하지 않으므로 같은 옵션을 다시 전달하세요. `--include-history`를 붙여도 작업 폴더 확인은 유지됩니다. 여러 경로를 한 프로젝트로 다루려면 [작업 명세](MEMORY_POINTERS.ko.md)에 별칭을 등록합니다.

### 측정값과 시점 구분

상태를 물으면 같은 작업 폴더와 대상, 같은 환경의 구체적인 단계 보고를 대조합니다. 임시 큐 등록 성공만으로 실제 앱 검증을 완료한 것으로 간주하지 않습니다. 나중에 같은 단계의 성공이나 실패가 명시되면 과거 미확인 상태를 현재 결과에서 제외합니다. 성공과 실패가 뒤바뀔 때는 반대 결과를 명시한 증거가 필요합니다. 요청문에만 기기명이 있거나 같은 답변 안에 다른 확인 사항이 남아 있으면 각각 대조합니다. 이력, 원인, 수정 커밋을 묻는 경우에는 이전 판단도 찾을 수 있습니다.

설정값을 검색할 때는 [설정 지시와 적용 답변](../src/agent_context_substrate/setting_revisions.py)을 대조합니다. 같은 작업 공간·대상·항목·단위에 대한 확정 보고가 있어야 과거 설정을 현재 결과에서 제외합니다. 이전 대화 차례에서 사용자가 장치 전환을 요청하고 답변도 같은 장치를 가리키면 바로 다음 설정을 그 장치와 연결합니다. 실패하거나 원복한 시도는 마지막 적용값을 대체하지 않습니다. 과거 기록을 보려면 이력을 명시하거나 `--include-history`를 사용하세요.

일반 지식 검색과 대화 검색은 검색어에 지정한 실행 방식(예: CLI, 데스크톱)과 배포 환경(예: 운영, 스테이징)을 구분합니다. 명시한 단위나 백분위에 해당하는 문장을 찾고, 답변에 생략된 환경은 해당 소제목과 요청에서 보완합니다. 질문 속 추정치와 측정 목표만으로는 실측값을 제시하지 않습니다. 명시적인 최신값 질문에서는 같은 대상·환경·단위로 식별된 측정끼리 원본 시각을 비교합니다. 과거 질문과 환경 간 비교는 구분합니다.

이 판정은 한국어와 영어의 일부 표현을 인식하는 규칙입니다. 긴 문장이나 생략된 명칭, 다른 단위는 놓칠 수 있습니다. 미리보기는 필요한 구절을 고르는 용도입니다. 빈 결과도 자료가 없다는 확정 판정은 아닙니다. 비교하거나 값을 인용할 때 원문에서 조건을 확인하세요.

### SQLite FTS5 인덱스 (`rebuild-search-index`)

`rebuild-search-index`는 wiki 페이지와 atom 그룹을 `data/index/search.sqlite`에 색인합니다. FTS5(SQLite 내장 전문 검색)의 두 tokenizer를 씁니다. `trigram`은 3글자 부분 문자열 단위라 한국어 조사·어미가 붙은 단어나 식별자 일부도 찾고, `unicode61`은 단어·접두어 단위로 BM25(문서 길이를 보정한 단어 빈도 점수) 순위를 냅니다.

- 임시 파일에 만든 뒤 `os.replace`로 교체하므로 검색 중 반쯤 만들어진 인덱스를 읽지 않습니다. `meta` 테이블에 `schema_version`과 원본(wiki 페이지·atom 파일의 경로/mtime/크기) fingerprint를 기록합니다.
- `search-knowledge --backend auto`(기본)는 인덱스가 `fresh`일 때만 어휘 검색 순위와 두 전문 검색 순위를 합칩니다. 각 목록에서 순위가 r인 후보에 1/(60+r)을 더하는 RRF 방식입니다. 인덱스가 없거나 스키마가 다르거나 원본이 바뀌었으면 어휘 검색만 씁니다. `--backend lexical`도 인덱스를 무시합니다. 일반 지식 검색에서 두 방식 모두 마지막에 질문과 근거의 관련성을 평가합니다. 최종 `score`는 정답일 확률을 뜻하지 않습니다.
- 상태 확인: `rebuild-search-index --status`.
- 자동 갱신(`refresh_derived_indexes`): 검색 인덱스와 기본 TopicMap(`data/index/topic_map.json`, `.md`)을 함께 갱신합니다. 둘 다 원본에서 다시 만들 수 있는 파생물이라, 실패해도 파이프라인을 멈추지 않고 상태만 남깁니다. 검색은 원본 파일 기준으로 계속 맞게 동작합니다.
  - 검색 인덱스는 `fresh`가 아닐 때만 다시 만듭니다. TopicMap은 변경 fingerprint가 없어 호출될 때마다 다시 만들며, 임시 파일에 쓴 뒤 교체합니다. `--report-id`로 만든 다른 `topic_map*.json`은 건드리지 않습니다.
  - 상태 값: `fresh`/`rebuilt`/`missing`/`disabled`/`unavailable`/`error`.

  | 시점 | 없을 때 새로 만듦 | 기록 |
  | --- | --- | --- |
  | Codex·Claude finalize의 wiki auto 단계 뒤 | 예 | artifact의 `search_index_status`, `topic_map_status` |
  | `apply-wiki-patch --apply` 뒤 | 예 | `search_index=<상태> topic_map=<상태>` 출력 |
  | `extract-atoms`, `review-promotion`, `atom-revisions approve/reject` 뒤 | 아니요(있을 때만 갱신) | 같은 형식 출력 |

  - wiki 경로는 인자로 받은 값, 없으면 검색 인덱스의 `meta.wiki_root`, 그것도 없으면 설정된 wiki root 순서로 정합니다.
  - 끄려면 `ACS_SEARCH_INDEX_AUTO=0`(검색 인덱스), `ACS_TOPIC_MAP_AUTO=0`(TopicMap).
- 평가(`eval-retrieval --backend hybrid`): lexical 대비 MRR 0.789 → 0.817(ranking 범주 0.417 → 0.625), 다른 지표는 같고 latency는 fixture에서 약 10ms → 21ms입니다. 기준선은 `baseline.hybrid.json`입니다. 의역·언어 교차 질의는 어휘 기반으로는 못 찾으므로 `--expand`(아래 질의 확장)를 선택적으로 씁니다.

### 검색 품질 평가 (`eval-retrieval`)

검색 방식을 바꾸기 전후를 같은 기준으로 비교하려고 고정 corpus 평가를 둡니다. corpus는 `project/`(project root), `wiki/`, `queries.jsonl`로 구성되며, 평가는 임시 복사본에서 topic map을 다시 만든 뒤 실행하므로 fixture를 수정하지 않습니다.

- 각 질의는 `expected`(정답 hit id: `wiki:<path>`, `claim:<atom_id>` 등 provenance 항목) 또는 `abstain: true`(아무것도 나오지 않아야 함)를 가집니다. `forbidden`(상위 k에 나오면 안 되는 id, 예: 대체된 지식), `as_of`, `include_history`, `mode`도 지정할 수 있습니다.
- 지표: Recall@5/10(정답 하나 이상), full-evidence recall(정답 전부), MRR(첫 정답 순위의 역수 평균), forbidden rate, abstain accuracy, p50/p95 latency(질의별 중앙값 기준). 카테고리(symbol, korean, paraphrase, multi_session, update, point_in_time, ranking, abstain)별 지표도 냅니다.
- 기준선: `tests/fixtures/retrieval_eval/baseline.lexical.json`은 현재 lexical 검색의 품질 지표입니다(latency는 기계마다 달라 제외). 테스트가 이 값과 일치하는지 확인하므로, 검색을 개선했다면 `--write-baseline`으로 갱신하고 변경 이유를 커밋에 남깁니다.

```bash
agent-context-substrate eval-retrieval --corpus tests/fixtures/retrieval_eval \
  --baseline tests/fixtures/retrieval_eval/baseline.lexical.json --fail-on-regression
```

현재 lexical 기준선에서 의역(paraphrase)·언어 교차 질의와 순위(ranking) 질의가 약점입니다. 이후 검색 변경(atom source, FTS 인덱스)은 이 지표가 나빠지지 않을 때만 기본값이 됩니다.

#### 실데이터 평가: 연속 세션 쌍 (`build-retrieval-eval`, `eval-retrieval --live`)

고정 fixture는 질의를 사람이 만들었으므로 실제 사용과 다를 수 있습니다. `build-retrieval-eval`은 finalize ledger에서 같은 폴더(cwd)에서 이어진 세션 A→B 쌍을 찾아, B의 첫 요청을 질의로, A를 정답으로 삼습니다("여기서 전에 뭘 했지?"를 실제로 묻는 상황).

- 정답은 `expected_sessions`: hit의 provenance나 id에 A의 session id가 있으면 정답입니다(packet, atom, recovery brief 무엇이든).
- `before`(B의 시작 시각) 이후에 시작한 세션의 hit는 채점에서 뺍니다. B 자신이나 그 뒤 세션이 답이 되는 누수를 막습니다.
- 제외: 주입된 텍스트(`<environment_context>`, `# AGENTS.md`, 컨텍스트 압축 이어쓰기 문구), 사람이 쓴 요청이 2개 미만인 단발 실행(`codex exec` 스모크, 서브에이전트), 앞 세션과 첫 요청이 같은 fork, 14일 넘게 떨어진 쌍.
- `eval-retrieval --live`는 corpus를 복사하지 않고 실제 project/wiki를 읽기 전용으로 평가합니다. 질의 파일은 개인 대화가 들어 있으므로 저장소에 커밋하지 않습니다.

```bash
agent-context-substrate build-retrieval-eval --project-root . --output <scratch>/pairs.jsonl
agent-context-substrate eval-retrieval --live --project-root . --wiki-root "<wiki>" --queries <scratch>/pairs.jsonl
```

2026-12-18 실데이터(24쌍: Claude Code 15, Codex 9) lexical/auto 기준: recall@5 0.292, recall@10 0.375, MRR 0.175, p50 약 0.9초. 다음 세션의 첫 요청은 앞 세션과 어휘가 거의 겹치지 않는 경우가 많아("커밋해줘", "도움말 갖고왔어"), 검색만으로 이어지는 작업을 찾는 데는 한계가 있습니다. 이 경우는 SessionStart 훅(같은 폴더의 최근 recovery brief 주입)이 담당합니다.

#### 질의 확장 (`--expand`)

`search-knowledge`와 `eval-retrieval`의 `--expand {off,auto,codex-cli,claude-cli}`는 LLM이 질의를 최대 3개(다른 표현, 한↔영 번역, 핵심 용어)로 바꿔 쓰게 하고, 원 질의와 함께 각각 검색한 뒤 RRF(Reciprocal Rank Fusion: 여러 순위 목록에서 `가중치/(60+순위)`를 합산해 합치는 방식, 점수 척도가 달라도 됨)로 합칩니다. 원 질의의 가중치는 1.0, 재작성은 0.8입니다.

- 기본값은 `off`입니다. `auto`는 setup-claude 설정의 `llm_cli`(없으면 claude)를 먼저 쓰고 실패하면 다른 CLI를 씁니다. Claude 경로는 `--claude-cli-command`, 없으면 setup-claude 설정을 씁니다.
- 재작성 결과는 `data/cache/query_expansions.json`에 질의별로 캐시합니다. LLM 호출이 실패하면 캐시하지 않고 확장 없이 검색합니다.
- 원 질의 결과가 비어 있으면 재작성 결과도 버립니다. 답할 수 없는 질의는 여전히 빈 결과(abstain)여야 하기 때문입니다.
- `--expansions-file`(질의 → 재작성 목록 JSON)은 LLM 없이 같은 재작성을 재현하는 평가용 옵션입니다.

위 24쌍에서 재작성 3개를 쓴 측정(LLM CLI를 쓸 수 없어 이 구현 세션이 같은 프롬프트 규칙으로 만든 재작성을 `--expansions-file`로 사용): MRR 0.175 → 0.212, recall@5 0.292 그대로, recall@10 0.375 → 0.333, p50 0.9초 → 3.7초(검색 4회, LLM 호출 시간 제외). 순위는 다소 좋아지지만 재현율은 늘지 않고 지연이 커서 기본값으로 켜지 않습니다. 의역·언어 교차 질의가 많은 수동 검색에서 선택적으로 씁니다.

wiki lint는 provenance, index/orphan/broken links, `lang: ko|en`, generated/transient page quality를 검사합니다. 내부 graph lint는 micro parent, unit micro references, packet raw pointers를 검사합니다. semantic lint는 promotion/atom/patch 기록의 일관성을 검사하며 모든 모순·중복·staleness를 자동 해결하지 않습니다.

semantic lint(`lint-promotions`, `lint-wiki --semantic`)의 내용 검사는 LLM 없이 문자열로만 판단하는 경고이며, 아무것도 고치지 않습니다.

- `claim_value_conflict`: 숫자만 다르고 나머지 문구가 같은 active claim이 서로 다른 세션에 있음(예: timeout 30초와 45초). 낡은 쪽을 supersede하라는 신호입니다. 같은 세션 안의 것은 목록으로 보고 제외합니다.
- `near_duplicate_claim`: 글자 3-gram(연속한 세 글자 조각) 집합의 Jaccard 유사도(교집합/합집합)가 0.85 이상이고 숫자가 같음. 문구가 완전히 같으면 `duplicate_claim`입니다.
- `low_signal_claim`: 12자 미만이거나 콜론으로 끝나는 제목·조각.
- `stale_open_question`: 마지막으로 본 지 30일이 지난 open question. 날짜가 없는 질문은 판단하지 않습니다.
- 표현이 다른 모순("지원한다"와 "지원하지 않는다")은 찾지 못합니다.

evidence/target 누락 경고는 검토가 남은(pending, accepted) 후보에만 냅니다. 여러 후보를 한 patch로 적용한 기록은 `candidate_ids` 전체를 적용된 것으로 봅니다.

#### 오래된 export 압축 (`prune-exports`)

```bash
agent-context-substrate prune-exports --project-root . --older-than-days 30        # 미리보기
agent-context-substrate prune-exports --project-root . --older-than-days 30 --yes  # 적용
```

- 마지막으로 쓴 지 N일(기본 30일)이 지난 `data/exports/raw`, `data/exports/evidence`의 JSON을 같은 자리의 `<id>.json.gz`로 압축합니다. Codex나 Claude Code가 자기 transcript를 지우면 raw export가 유일한 사본이므로 삭제하지 않습니다. 압축본을 다시 풀어 SHA-256이 원본과 같을 때만 원본을 지웁니다.
- ledger의 경로는 그대로 둡니다. raw를 읽는 코드는 [`artifact_archive.py`](../src/agent_context_substrate/artifact_archive.py)를 거쳐 원본이 없으면 압축본을 읽고, 완료 판정도 압축본을 인정하므로 오래된 세션이 다시 finalize되지 않습니다. 새 reader도 이 모듈을 써야 합니다.
- packet, summary, recovery brief, lint 결과는 검색과 복구가 직접 읽으므로 건드리지 않습니다.
- `--include-tmp`는 `data/exports/tmp-*`(스모크 테스트 잔여물) 중 모든 파일이 기준보다 오래된 폴더를 **삭제**합니다. 기본은 꺼져 있습니다.
- finalize lock을 잡고 실행하며, symlink와 junction은 따라가지 않습니다. 자동 실행은 없습니다.
- 압축된 파일이 있는 상태에서 이 기능이 없는 이전 버전으로 되돌리면 해당 raw를 읽지 못합니다. 이때는 `gunzip`으로 풀면 됩니다.

#### 위키 페이지 본문 구조와 정리 (`wiki-tidy`)

flexible 쓰기는 페이지에 섹션을 덧붙이지 않고 [`wiki_page_body.py`](../src/agent_context_substrate/wiki_page_body.py)로 본문 하나를 갱신합니다. 제목은 페이지의 `lang`을 따릅니다.

- 제목 아래 `> 한 줄 정의`: 사람이 쓰거나 `wiki-tidy --definitions`로 넣습니다. 자동 쓰기는 정의를 만들지 않고, 있는 정의는 바꾸지 않습니다. index 요약은 이 정의를, 없으면 첫 번째 현재 문장을 씁니다.
- `현재 이해`: 문장마다 출처 세션을 가리키는 각주가 붙습니다. 같은 세션이 다시 finalize되면 새 문장이 그 세션의 이전 문장을 대신합니다. 다른 세션이 함께 뒷받침하는 문장은 남습니다.
- `이전 기록`: 새 버전에서 빠진 문장을 접힌 callout(Obsidian의 접기 상자)으로 보관합니다. 숫자가 모두 포함되고 문구가 비슷한(글자 3-gram 유사도 0.55 이상) 문장만 중복으로 보고 버립니다.
- `관련 문서`: 문장에 이름이 실제로 나온 페이지만 연결합니다.
- `출처와 근거`: 세션당 각주 하나입니다. claim id와 메시지 번호는 frontmatter `sources`에 남습니다.
- 사람이 쓴 문단, 다른 섹션, 각주는 그대로 둡니다.

예전 방식으로 쌓인 페이지는 한 번 정리합니다.

```bash
agent-context-substrate wiki-tidy --project-root . --wiki-root <WIKI>                                  # 미리보기
agent-context-substrate wiki-tidy --project-root . --wiki-root <WIKI> --definitions defs.json --yes    # 적용
```

- 바뀌는 파일은 먼저 `data/wiki_patches/tidy-backups/<시각>/`에 복사하고, 쓰기가 실패하면 되돌립니다. wiki writer lock을 잡고 실행합니다.
- 예전 형식 페이지의 관련 문서가 링크 3개 이하뿐이면 자동 생성된 무관한 링크로 보고 다시 계산합니다.
- `index.md`에서는 ACS가 쓴 요약만 바꾸고 중복 줄을 합칩니다. 사람이 쓴 설명은 그대로 둡니다.
- 페이지는 삭제하지 않습니다. 시험용으로 보이는 페이지는 `looks_like_test_page`로 알리기만 합니다.

#### 주제별 문서 작성 (`wiki-compile`)

문장 단위 쓰기는 대화 하나가 여러 페이지에 문장을 밀어 넣습니다. `wiki-compile`은 반대로 주제 하나가 관련 대화 전체에서 근거를 모아 문서를 통째로 다시 씁니다.

```bash
agent-context-substrate wiki-compile --project-root . --wiki-root <WIKI> --define topic.json   # 주제 등록
agent-context-substrate wiki-compile --project-root . --wiki-root <WIKI>                       # 안 읽은 분량 확인 (LLM 없음)
agent-context-substrate wiki-compile --project-root . --wiki-root <WIKI> --build               # 초안 작성과 검증
agent-context-substrate wiki-compile --project-root . --wiki-root <WIKI> --publish             # 바뀌는 파일 미리보기
agent-context-substrate wiki-compile --project-root . --wiki-root <WIKI> --publish --yes       # 위키에 반영
```

주제는 `<WIKI>/_system/topics.json`에 저장합니다.

```json
{"page": "MIC 분석 앱", "scope": "다룰 범위를 설명하는 한두 문장", "terms": ["관련 대화를 찾는 말"], "replaces": ["이 문서로 합칠 기존 페이지"], "min_mentions": 5}
```

1. **근거 수집** ([`wiki_evidence.py`](../src/agent_context_substrate/wiki_evidence.py)): `terms`가 `min_mentions`번 이상 나온 대화에서 해당 메시지와 앞뒤 메시지를 읽습니다. 도구 출력과 주입된 문맥은 제외합니다. 인용문이 원문에 없는 메모는 버립니다. 읽은 메시지의 해시를 저장하므로 다음에는 새 메시지만 읽고, 사용 한도로 중단돼도 같은 명령으로 이어집니다.
2. **작성** ([`wiki_compile.py`](../src/agent_context_substrate/wiki_compile.py)): 정의, 요약, 주제에 맞는 섹션, 용어 표를 씁니다. 메모 번호가 없는 문장은 버립니다(일반 용어 설명은 예외). 새 근거가 없는 주제는 다시 쓰지 않습니다. 문장과 표 행은 합쳐서 80개 이하로 요청하고, 120개(용어 포함)를 넘으면 한 번 줄여 쓰게 합니다.
3. **검증**: 별도 LLM 호출이 문장마다 원문 발췌와 대조합니다. 고친 문장은 한 번 더 검증하고, 그래도 뒷받침되지 않거나 판정이 없는 문장은 뺍니다. 원래 대화에 잘못된 내용이 있으면 잡지 못합니다.
4. **반영** ([`wiki_publish.py`](../src/agent_context_substrate/wiki_publish.py)): 합쳐진 페이지를 `data/wiki_patches/compile-backups/<시각>/`으로 옮기고 다른 문서의 링크와 index를 고칩니다. 쓰기가 실패하면 되돌립니다. 검증에서 30% 넘게 빠진 초안과, 반영 후 사람이 고친 페이지(`--overwrite-edits` 없을 때)는 거부합니다.

- 반영된 주제의 페이지와 합쳐진 이름은 문장 단위 자동 쓰기에서 제외됩니다. 등록만 하고 반영하지 않은 주제는 예전 방식 그대로입니다.
- 근거, 초안, 미리보기는 `data/wiki_compile/`(git 제외)에 있습니다. 자동 실행은 없습니다.
- ACS 프로젝트 폴더에서 한 대화는 위키 자체를 이야기하므로 기본으로 제외합니다. 필요하면 주제에 `"include_acs_sessions": true`를 넣습니다.
- `--llm auto`는 setup-claude가 고른 CLI(없으면 Codex)를 먼저 쓰고 실패하면 다른 CLI를 씁니다.
- 단계마다 모델과 추론 강도가 다릅니다([`structured_llm.py`](../src/agent_context_substrate/structured_llm.py)). `--model STAGE:CLI=MODEL[@EFFORT]`로 바꿉니다(예: `--model read:codex=gpt-6.1-terra@low`). 모델 이름이 `default`면 CLI 기본 모델을 쓰는데, Codex에서는 가장 비싼 모델일 수 있습니다.

| 단계 | Codex | Claude | 이유 |
|---|---|---|---|
| `read` 근거 읽기 | `gpt-6.2-sol`, low | `haiku`, low | 호출이 가장 많고, 인용문이 원문에 있는지 코드가 확인함 |
| `write` 문서 작성 | `gpt-6.2-sol`, medium | `sonnet`, medium | 호출이 적고 품질을 좌우함 |
| `check` 문장 검증 | `gpt-6.2-sol`, low | `sonnet`, low | 마지막 단계라 놓친 오류가 그대로 위키에 들어감 |

- 끝나면 단계별 호출 수와 토큰을 `usage` 줄로 출력합니다.
- 읽기 모델은 실제 대화로 비교해 정했습니다(2026-12-19, 추론 강도 low, 찾은 사실 수). `gpt-6-luna`는 인용 오류는 적지만 대화에 따라 대부분을 놓칩니다. Claude는 CLI 대신 같은 모델의 에이전트로 쟀습니다.

| 대화 | gpt-6-luna | gpt-6.1-terra | gpt-6.2-sol | gpt-6.3-astra | haiku | sonnet |
|---|---|---|---|---|---|---|
| A | 6 | 15 | 24 | 33 | 24 | 26 |
| B | 2 | 19 | 32 | 36 | 25 | 32 |
| C | 33 | 32 | 35 | 36 | - | - |

RecoveryBrief는 task/macro context, decisions/progress, files/pages, next actions/open questions, risk notes, provenance를 담습니다. ledger의 `summary_unit_path`(없으면 `data/exports/summaries/<packet_id>-unit-v2.json`)에 구조화된 unit summary가 있으면 그 `next_actions`를 먼저 쓰고, `open_questions`, `risk_notes`와 packet에 없는 decisions/progress를 보충합니다. 이때 `summary_source`는 `unit_summary_v2`, 아니면 `packet`입니다. 읽을 수 없는 V2 파일은 무시합니다. `quality_gate`는 누락 항목과 score를 보고합니다. finalize 성공과 독립적인 품질 신호이며 부족한 brief의 저장을 자동 차단하지 않습니다.

## 8. 설치와 이식성

[`distribution.py`](../src/agent_context_substrate/distribution.py)가 packaged assets를 설치합니다. Hermes `install-plugin`은 `~/.hermes/plugins/agent-context-substrate`, `install-context-engine`은 `<HERMES_AGENT_ROOT>/plugins/context_engine/agent_context_substrate`를 사용합니다. `setup-codex`는 Codex plugin, local JSON config, hook/marketplace 설정을 다루며 `install-codex-plugin`은 하위 asset 설치 명령입니다. plugin은 MCP server/app을 등록하지 않습니다. `doctor`, `doctor-codex`, `fresh-install-smoke`는 진단/검증 명령이지 여기서 실행 성공을 주장하는 근거가 아닙니다.

공통 `SessionBundle`이 있어도 Hermes 중심 경계가 남아 있습니다. `HarnessPaths.state_db_path`, `extract-session`, `build-context-packet`, raw-message retrieval은 Hermes 입력을 사용합니다. `RawSessionReference.source_ref()`는 Codex 외의 source를 Hermes prefix로 처리하므로 새 adapter에는 provenance namespace 변경도 필요합니다.

과거 HOME/Windows custom-command parsing 문제를 현재 결함으로 유지하지 않습니다. `paths.py`는 `HOME`을 우선하며 external command splitter는 Unix `shlex.split`과 Windows `CommandLineToArgvW`를 구분하고 shell 없는 실행을 유지합니다. 공백 포함 경로는 quoting이 필요합니다. 생성 `local_config.py`는 source escape 문자열이 아닌 runtime `Path` 값으로 확인해야 합니다. Windows symlink 검증은 OS 권한/Developer Mode에 영향을 받으므로 해당 환경의 skip을 보안 검증 통과로 간주하면 안 됩니다.

OpenCode/Gemini adapter는 아직 포함되지 않았으며, 새 adapter는 Hermes/Codex의 home layout을 가정하지 않고 자체 state/session root를 주입해야 합니다. 추가 agent 지원을 주장하기 전에는 explicit roots, source/role/event mapping, provenance namespace, host LLM router, lifecycle hook/watcher scope, platform path/command handling을 검증해야 합니다. 현재 packaged integration 범위는 Hermes, local Codex, Claude Code이며 범용 adapter protocol이나 모든 Windows 설정 지원을 보장하지 않습니다.

## 9. CLI 확인과 설계 문서의 경계

최신 옵션은 로컬 CLI help로 확인하세요. 다음은 설정이나 raw 세션을 변경하지 않는 help 조회입니다.

```powershell
agent-context-substrate build-context-packet --help
agent-context-substrate codex-finalize --help
agent-context-substrate codex-watch --help
agent-context-substrate codex-jobs --help
agent-context-substrate claude-status --help
agent-context-substrate extract-atoms --help
agent-context-substrate apply-wiki-patch --help
agent-context-substrate search-knowledge --help
```

[`cli.py`](../src/agent_context_substrate/cli.py)와 `commands/`가 실제 명령 계약입니다. patch apply는 `--patch-file`과 선택적 `--apply`를 사용하며 `--patch-id`/`--dry-run`은 현재 apply parser 옵션이 아닙니다. `build-topic-map`은 source graph 생성 명령이며 query 기반 graph 검색은 `search-knowledge --mode graph`입니다.

과거 `spec.md`와 세 구현 계획은 현재 안내에서 제거했으며 Git 이력에 남아 있습니다. flexible wiki 모델은 root의 `<Title>.md`(`placement_policy: emergent-root`)를 기본 target으로 삼고 category/type은 열린 vocabulary이며, 기존 `registry-folder` vault는 opt-in 호환 모드로 유지됩니다. 아직 평가할 설계 목표는 curated promotion target과 언어별 wiki template rendering, 외부 참조의 source-card ingestion입니다. 구현한다면 명시적 provenance와 wiki 변경 전 검토가 필요합니다. 이는 현재 기능이나 release 약속이 아닙니다. snapshot과 소스가 runtime 설명의 기준이며 한국어/영어 가이드도 동일한 default/opt-in/adapter 구분을 유지합니다.
