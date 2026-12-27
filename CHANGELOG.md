# Changelog

All notable changes to Agent Context Substrate are summarized here.

## Unreleased

### Local console and migration

- Inspect project tasks, evidence, wiki proposals and usage in the [read-only console](docs/LOCAL_UI.ko.md). Only loopback sessions can open masked sources, on explicit request.
- Add [per-project migration and rollback](docs/MIGRATION.ko.md) with resumable private snapshots, query checks, ledger replay and fingerprint checks before restoring Markdown. Exclude backups from live wiki search. Global routing stays unchanged.

### Evidence and session recovery

- Rank each statement against the requested subject, environment, time, unit and status. Preserve each part of a comparison and distinguish observations from proposals, examples and missing results. Prefer the latest applicable source, including when exports arrive out of order.
- Add bounded per-request extracts to new context packets. Keep repeated answers tied to the matching request and label nearby requests separately. Existing packets and numeric passage links stay readable. The derived conversation index rebuilds to v17 on first use.
- Use `--workspace` to restrict retrieval and opening to the recorded folder. Check full directories when comparing revisions. Match verified project names and abbreviations without letting a folder hint override explicit evidence elsewhere.
- Recheck saved links, titles, graph paths, proposals and recovery packets against the current evidence and approved corrections. Use `recall --include-history` to inspect earlier readings and `--per-session` to adjust the conversation limit.
- Preserve confirmed decisions, conditions, identifiers and unfinished work in local summaries. Require supporting evidence for completion, skip duplicate progress at session start and mask local paths and network shares. Re-exporting may change evidence fingerprints.

### Collection and verification

- Add optional Codex SessionStart recovery and [ordered Stop auditing](docs/MEASUREMENTS.ko.md). Preserve existing collection restrictions on reinstall. Check workspace and session identity before export and omit excluded identifiers from new receipts.
- Handle compressed and rotated Codex transcripts, distinguish missing threads from retryable failures and include zstd support in the Windows installation for Python 3.11–3.13.
- Compare retrieval builds with interleaved timings and separate human review for answers, summaries, wiki and interface tasks. Detect changed inputs, attribution errors, unstable rankings and incomplete reports. See [quality checks](docs/QUALITY_VALIDATION.ko.md) and [live validation](docs/LIVE_VALIDATION.ko.md).
- Add `scripts/benchmark_wiki.py --sweep` for partial and full rewrites. Keep optional input estimates separate from measured usage. Cost comparisons require matching tasks, verified quality, complete metering and comparable charges.
- Include synthetic fixtures and verification tools in the source archive. Check installed metadata, entry points, hook assets and package bytes. Use `scripts/verify_install.py --pytest` to verify module locations before and after the test run.

### Earlier changes in this development cycle

- Reserve compiled wiki topics, trace corrections to quoted sections, block stale or conflicting drafts, and recover interrupted publication. Use `wiki-review` for local review history and paired human scoring.
- Add optional input reservations, context profiles, resumable wiki checks and section rewrites. [Configuration and measurement](docs/WIKI_COST_REVIEW.ko.md).

- Add opt-in incremental Micro summaries, evidence-backed episode recovery and automatic ranges for project task links. Preview changes with `rebuild-recovery-briefs --episodes --dry-run`. See [episode recovery](docs/EPISODE_RECOVERY.ko.md).

- Add optional project-scoped task search and evidence-backed one-hop relations. Compare tree, relation and passage rankings with `scripts/benchmark_memory.py`. Existing search defaults are unchanged.

- Link tasks to original message ranges across sessions with `memory-index`. Resolve scoped evidence and approved correction history via `expand-hit --memory-project`. See [memory pointers](docs/MEMORY_POINTERS.ko.md).

- Correlate Codex and Claude Stop receipts, retries, replacement jobs and recovery artifacts. Inspect pre-registration failures with `doctor-codex`, `health` and `hook-traces`.
- Add time-filtered retrieval benchmarks, recent-session comparison, private `quality-review` sheets and opt-in `token-usage` reports. See [measurement procedures](docs/MEASUREMENTS.ko.md).

- Recovery briefs now read the structured unit summary (`*-unit-v2.json`): its explicit `next_actions` lead, and `open_questions`, `risk_notes` and missing decisions/progress are merged in. Briefs record `summary_source` and `risk_notes`.
- Add read-only `health` for recovery quality, summary backends, review backlog, write-judge outcomes, job state and export storage against default targets (`--json`, `--fail-on-warn`).
- Add `rebuild-recovery-briefs` (`--dry-run`, `--session-id`) to backfill recovery briefs for finalized sessions.
- LLM summary prompts ask for concrete next steps in `next_actions` when work is unfinished.
- The Claude Code plugin adds a SessionStart hook: a new session (`startup`, `/clear`) receives the newest recovery brief from the same workspace as `additionalContext`, within a 4,000-character budget. Off switch: `ACS_SESSION_START=0` or `session_start_enabled=false`.
- Add read-only `session-context` to preview that context for a folder.
- Read zstd-compressed Codex rollouts (`rollout-*.jsonl.zst`, which Codex now writes for archived and older sessions) through Python 3.14's `compression.zstd` or the `zstandard` package. Without a decoder those threads are skipped instead of failing every Codex Stop hook with a UTF-8 decode error, and rollout text is decoded with replacement for stray invalid bytes.
- The wiki write judge now sees each operation's changed lines (a unified diff with a little context), sized to fit the LLM input limit, instead of 150-character excerpts of the whole page. On live proposals 133 of 138 operations fit whole.
- Add `review-queue` (`show`, `accept`, `reject`, `expire`, `dedupe`) to review promotion candidates in batches; writes need `--yes`. New candidate statuses `expired` and `duplicate`.
- Re-finalizing a session no longer resets reviewed candidates to `pending`: reviews and the first-queued time (`created_at`) carry over by claim, and a claim already pending or applied in another packet is recorded as `duplicate`.

## v0.2.3

- Exclude injected Codex workspace-instruction and environment messages from conversation summaries while retaining original rollout line provenance.
- Preserve literal instruction examples when explicit user-input events identify them, and retain mixed or quoted requests.

## v0.2.2

- Default Codex setup, wizard, and repair to the plugin-owned Stop hook; retain the global user hook only as an explicit opt-in.
- Back up and retire ACS-only global hook files during migration so Codex no longer reports mixed user hook representations alongside other integrations' TOML hooks.
- Preserve unrelated hook handlers and metadata, and avoid reporting a missing optional user hook as a problem in plugin mode.

## v0.2.1

### Fixed

- Read the Windows plugin root inside Python so bundled Stop hooks also launch from PowerShell sessions and paths containing shell metacharacters.
- Select one Stop trigger during installation; user-hook mode disables bundled registration, while plugin mode removes only ACS user handlers and preserves unrelated hooks.
- Keep older versioned plugin caches available to running hosts during reinstall.
- Record hook installation paths and launcher Python; preserve Unicode CLI errors as valid JSON on Windows.
- Add shell-level Windows launcher, installation mode-switching and mixed-handler regression coverage.

### Documentation

- Add a linked architecture preview to both READMEs and publish the standalone interactive diagram from `main` under `docs/site/`.
- Consolidate installation, runtime, operations and release guidance; align command examples, hook trust, opt-in summary modes and wiki review behavior with source.
- Remove superseded design and implementation plans from the current documentation; their history remains in Git.

## v0.2.0 - local release candidate

### Added

- Evidence-backed v2 summary artifacts with heuristic, agent-LLM, hybrid, and custom-command summary modes.
- Structured atom layer for claims, decisions, entities, concepts, and questions.
- Promotion candidate queue with judge-gated `propose`, `apply-managed`, and `apply-flexible` wiki flows.
- Recovery brief exports now include a `quality_gate` with score/issues for task title, macro context, work state, active context, next-step/open-question, and provenance coverage.
- Semantic lint checks across promotions, patches, claims, concepts, and open questions.
- Topic map graph generation over wiki pages and substrate artifacts.
- Request-time retrieval expansion over promotion candidates, wiki patch proposals, applied patch logs, and topic-map paths.
- Context-engine retrieval tool schema exposes `mode="recovery"` for prior-work recovery searches.
- `review-promotion` CLI for evidence preview and accept/reject/supersede/apply status updates on promotion candidates.
- Emergent-root wiki placement, minimal guide-based vault skeleton, dynamic frontmatter-driven MOC registration, and portable Codex wiki-root resolution.
- Recoverable wiki apply transactions covering target pages, `index.md`, `log.md`, promotion state, and `applied.jsonl`.
- Typed `WikiPageIntent`, shared `SessionBundle` finalization services, isolated Codex execution helpers, and a thin installed Stop-hook bootstrap.
- Windows Codex live-write validation workflow using isolated temporary project and wiki roots.
- Lightweight Ruff lint gate for release checks.
- Claude Code adapter: `claude_source` transcript parsing, a non-blocking plugin Stop hook, a durable `claude_jobs.sqlite3` queue drained by the shared worker loop, `setup-claude`/`claude-status`/`claude-jobs`/`claude-worker`/`claude-finalize` commands, and a local `acs-local` Claude Code marketplace.

### Changed

- `packet-only` remains the default; legacy full wiki promotion is documented as explicit compatibility behavior.
- New Codex installs default to `summary_mode=auto`, `wiki_auto_mode=apply-flexible`, `wiki_write_judge_mode=auto`, `wiki_auto_min_score=0.85`, and `workspace_scope=all`.
- Automatic flexible writes use vault-root `<Title>.md` pages by default. Folder routing is an explicit `registry-folder` compatibility policy, while category/type metadata remain open vocabulary.
- Unregistered categories are non-blocking. Blocking lint protects provenance, discoverability, links, safe paths, and internal graph integrity; language, structure, and category quality remain advisory.
- The Codex plugin stores `%USERPROFILE%\Documents\LLM Wiki` as a portable default template and resolves the effective root at runtime. Explicit and legacy absolute roots remain supported.
- `extract-atoms` now exports all structured atom JSONL files, not only claims.
- `lint-promotions` now loads atom JSONL files when available and validates patch/candidate/log integrity (`patch_without_candidate`, `applied_patch_missing_log`).
- `apply-wiki-patch` default apply scope is now locked to alpha-safe operations: `create_page`, `insert_claim_block`, `append_managed_section`, and `append_section`. Experimental `add_link` and `mark_stale` proposals are skipped by default instead of being applied as alpha guarantees.
- Release hygiene now ignores generated atom, promotion, patch, lint, cache, and topic-map artifacts.
- Artifact export IDs are validated before writing reports, packets, topic maps, and raw-session exports.
- Custom-command summarizers run without a shell after `shlex` parsing to reduce command-injection risk.
- `build-context-packet --summary-mode ...` now prints stderr warnings when v2 summaries fall back to heuristic output.
- CLI command execution now delegates remaining command groups into `commands/*` handler modules.
- Artifact, promotion queue, wiki patch, and semantic-lint helper logic now lives in `artifact_pipeline.py` instead of `cli.py`.
- Legacy promotion registration updates now live in `wiki_registration.py` instead of `cli.py`.
- Build-context-packet summary routing, LLM safety option, and V2 export glue now live with the build-context command handler instead of `cli.py`.
- Legacy promotion packet loading and slug default helpers now live with the legacy promotion command handler instead of `cli.py`.
- Retrieval hit-id encoding/decoding now lives in `retrieval_ids.py` as the first retrieval decomposition seam.
- Retrieval JSON/text source loading helpers now live in `retrieval_sources.py`, keeping source IO separate from retrieval scoring and ranking.
- Retrieval tokenization, lexical scoring, snippet creation, and hit ranking now live in `retrieval_scoring.py`.
- Retrieval hit result dataclasses now live in `retrieval_types.py`, keeping public retrieval types separate from the facade.
- Retrieval topic-map search, graph neighbor traversal, and readable path hit helpers now live in `retrieval_graph.py`.
- Context packet construction now rejects unit summaries that reference missing micro summaries before export.
- V2 summary artifact construction now rejects unit summaries that reference missing micro summaries before writing summary/cache artifacts.
- V2 summary artifact construction now runs summary-lint invariants before writing summary/cache artifacts.
- V2 summary artifact IDs are validated before evidence, summary, or cache paths are constructed.
- Context packet export validates packet IDs before creating export directories.
- V2 summary artifact construction rejects source/session ID mismatches before writing evidence or summary artifacts.
- Cached V2 summaries are validated before re-exporting evidence or summary artifacts.
- Malformed V2 summary cache payloads are converted into stable pipeline invariant errors before artifact re-export.
- V2 summary confidence values must be numeric, finite, and in the `0.0..1.0` range before export.
- V2 summary backend outputs must keep micro and unit `session_id` values tied to the source session before export.
- Session boundary typing now provides `SessionBundle` / `SessionMessage` conversion helpers, with evidence and summary builders accepting typed bundles while preserving raw bundle compatibility.
- Raw session extraction now exposes `build_typed_session_bundle(...)`, and packet construction uses the typed session boundary by default while preserving legacy raw JSON exports.
- Naming and session-processing policy helpers now accept typed `SessionBundle` inputs while preserving raw bundle compatibility.
- Session finalize integration now uses typed session bundles for process filtering and packet artifact construction.
- Hermes and Codex finalize paths now share packet, recovery, and summary artifact construction through `finalize_artifacts.py`.
- Summary and wiki-judge Codex execution now share process, timeout, output, and error normalization through `codex_exec.py` and `llm_runtime.py`.
- V2 summary pipeline and build-context command export now accept/use typed `SessionBundle` inputs while keeping raw bundle compatibility.
- Evidence and summary builders now read typed `SessionBundle` fields directly instead of round-tripping typed inputs through raw bundle payloads.
- V2 summary lint validation now accepts typed `SessionBundle` inputs directly, so the summary pipeline no longer round-trips typed sessions through raw bundle payloads for linting.
- Session finalize can pass an injected host agent-LLM router into `agent-llm` / `hybrid` summary modes, including model/budget/cache hints and LLM input-safety options.
- Agent-LLM and hybrid summarizer backends now attempt one JSON repair pass before falling back to heuristic summaries.
- Semantic lint now flags duplicate active claims and stale claim atoms.
- Wiki patch proposals include lifecycle metadata, and managed block conflicts are skipped with explicit reasons instead of being applied blindly.

### Historical validation

The following results were recorded for the local release candidate. They are not a current-checkout validation baseline.

- Hardened retrieval expansion and wiki patch planning against forged path traversal inputs.
- Project test suite: `408 passed, 12 skipped` on native Windows.
- Ruff: `All checks passed!`.
- Fresh-install smoke: `ok=True`, `retrieval_hit_count=1`, `expanded_content_length=14195`, `lint_issue_count=0`.
- Isolated live Codex E2E: `summary_mode=codex-cli`, write decision `apply_flexible` at score `0.95`, one root-level page applied, and `lint_issue_count=0`.
- Source and installed plugin Stop-hook assets were verified after setup; the real user wiki was not used as the E2E fixture.

## v0.1.0

- Public alpha release for packet-only session recovery, packaged Hermes Agent integration, install/doctor/fresh-install smoke commands, and read-only retrieval tools.
