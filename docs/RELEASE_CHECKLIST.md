# Release Checklist

Record the candidate commit, Python/platform, exact commands, exit codes, skips and limitations for each release. This checklist defines checks to run; it is not evidence that a live installation or test run succeeded. Python 3.11+ is required by `pyproject.toml`.

For docs-only edits, run section 1 checks relevant to the changed files; pytest, builds and install smoke are not required. Sections 2–4 apply to runtime/package releases or changes that affect those behaviors.

## 1. Read-only source and documentation review

- [ ] Review `git status --short --branch`, `git diff --check` and the staged diff; release only intended source files.
- [ ] Match version, license and CLI metadata in `pyproject.toml`, package metadata and changelog.
- [ ] Exclude private/generated `data/`, session DBs, rollout exports, vaults, local configs, credentials, caches and environment directories from commits and release assets.
- [ ] Audit tracked source/docs for personal paths and secrets; generic placeholders must be consistent. Review any intentional historical examples explicitly.
- [ ] Keep [Korean](USER_GUIDE.md) / [English](USER_GUIDE.en.md) guides and [Windows Korean](WINDOWS_CODEX_APP_SETUP.ko.md) / [English](WINDOWS_CODEX_APP_SETUP.md) instructions aligned with local CLI defaults and hook trust behavior.
- [ ] For Pages/diagram changes, confirm publishing from `main` `/docs`, `docs/index.html` redirects to `site/`, and `docs/site/index.html` plus `docs/site/preview.png` resolve. Check deployed URLs after publication; local file checks alone do not prove deployment.
- [ ] Check local links and command options against source or `--help`. Record these as documentation checks, not test execution or live smoke results.

## 2. Execute tests, lint and package build

Use a disposable checkout and virtual environment. These commands install dependencies and create build/test outputs; they are not read-only checks. Bash examples assume the repository root and an activated environment; on Windows activate `.venv/Scripts/Activate.ps1` instead of `.venv/bin/activate`.

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]' build
python -m pytest -q
python -m ruff check .
python -m build --outdir '<DIST_ROOT>'
```

- [ ] Run on the minimum supported Python and each release target platform; retain results without hard-coded test counts.
- [ ] Explain skips. Tests marked `integration` require a local Hermes Agent checkout/venv; skips do not establish Hermes runtime compatibility.
- [ ] Review `tests/test_distribution_assets.py`, distribution, Codex setup/hook and fresh-install fixture tests in the full suite.
- [ ] Inspect wheel and sdist contents, including the hidden Codex `.codex-plugin/plugin.json`, hooks, skills, Hermes plugin and context-engine assets. Reject bytecode, caches and private data.

Install the built wheel into another clean environment, then run outside the source checkout so editable imports cannot mask packaging defects:

```bash
python -m venv '<PACKAGE_TEST_ENV>'
. '<PACKAGE_TEST_ENV>/bin/activate'
python -m pip install '<DIST_ROOT>/<WHEEL_FILE>'
cd '<EMPTY_DIRECTORY>'
python -m agent_context_substrate.cli --help
agent-context-substrate --help
python -c "from importlib.resources import files; r=files('agent_context_substrate')/'assets'; print('\n'.join(str(p) for p in r.rglob('*') if p.is_file()))"
```

- [ ] Compare installed resources to `REQUIRED_ASSET_FILES` in `tests/test_distribution_assets.py`; check wheel version and import location. Build dependencies may require network access.

For the installed suite, install pytest in the wheel environment. From the repository root use

```bash
python -I -B scripts/verify_install.py --pytest -q -rs -p no:cacheprovider --tb=short
```

Require exit 0 and the final confirmation of installed module origins. Some older test modules insert the source directory when pytest collects them. Clearing pytest's `pythonpath` configuration alone leaves that behavior in place. The verifier compares package metadata and bytes first, imports the installed package, runs pytest and checks all loaded package modules again in the same process. Subprocesses created by individual tests can have their own import paths.

## 3. Isolated install and end-to-end smoke

Use the wheel environment. Prepare disposable project, wiki, Hermes home and Hermes Agent roots. The Hermes home must contain a valid fixture `state.db` with a known session; the fixture test in `tests/test_fresh_install_smoke.py` shows the required input. For real-session validation, use a consistent private DB snapshot in that disposable home and keep outputs private.

**All roots must be disposable:** `fresh-install-smoke` installs/overwrites the plugin in its supplied Hermes home, initializes the wiki, creates a project import shim and optionally installs the context engine. Temporary project/wiki roots alone do not protect a live Hermes home.

```bash
agent-context-substrate fresh-install-smoke --session-id '<KNOWN_SESSION_ID>' --hermes-home '<TEMP_HERMES_HOME>' --project-root '<TEMP_PROJECT_ROOT>' --wiki-root '<TEMP_WIKI_ROOT>' --hermes-agent-root '<TEMP_AGENT_ROOT>'
agent-context-substrate doctor --hermes-home '<TEMP_HERMES_HOME>' --project-root '<TEMP_PROJECT_ROOT>' --wiki-root '<TEMP_WIKI_ROOT>' --hermes-agent-root '<TEMP_AGENT_ROOT>' --fail-on-issues
```

- [ ] Require `ok=True`, existing raw/packet/lint/recovery artifacts, retrieval hits and expanded content greater than zero, and no lint issues. Retain actual results.
- [ ] Verify Codex packaged installation in disposable Codex home, project, wiki **and personal marketplace** roots with explicit `--personal-marketplace-root`; setup otherwise reaches the user's marketplace/cache. Use `setup-codex --dry-run` before the write.
- [ ] Use a fixture Codex DB/rollout for finalize, hook and watcher checks; observe hook event output and artifact creation. `watcher_fallback_available=ok` alone is not evidence of a running watcher.
- [ ] Codex defaults in the installed `local_config.json`: `trigger_strategy=hook-enqueue`, `summary_mode=auto`, `wiki_auto_mode=apply-flexible`, `wiki_write_judge_mode=auto`, `wiki_auto_min_score=0.85`, `workspace_scope=all`, plus a pinned `codex_cli_command` when a direct `codex.exe` exists. Run `doctor-codex --summary-smoke`; if doctor reports `service_tier="default"` in Codex `config.toml`, remove it or use a supported tier before treating summaries as healthy. Verify summary metadata shows `mode=codex-cli` or heuristic `fallback_from` / `fallback_reason`, and that an approved flexible write creates a root-level page, updates `index.md`/`log.md`, commits the transaction and ends with blocking `lint_issue_count=0`.
- [ ] Durable Codex Stop queue (use temporary project/wiki roots): a controlled Stop returns quickly and records `enqueued`, later `finalized`; `codex-status` shows zero pending jobs after drain and a recent worker heartbeat without `last_error`; installation does not backfill historical rollouts; repeated Stops supersede older pending generations; a transient failure enters `retry` and succeeds, an exhausted one enters `dead_letter` (visible via `codex-jobs list`) and `codex-jobs retry --job-id <ID>` requeues only that job; finalize-lock contention defers without consuming attempts; two worker launches leave one singleton processor; a crash after ledger commit but before acknowledgement recovers without repeating wiki side effects.
- [ ] Claude Code adapter (see [Claude Code setup](CLAUDE_CODE_SETUP.md)): `claude-status` reports the queue in `data/index/claude_jobs.sqlite3` and the worker; a controlled Stop is enqueued and finalized, and `claude-jobs` lists failures.
- [ ] Registry and defaults: `doctor-codex` reports `codex_plugin_registered=ok` (otherwise run `codex plugin add agent-context-substrate@personal --json`; the plugin may show under `Personal` or `Created by you`), `codex_user_hook_installed=not-required` for the default bundled hook, and the wiki default template `%USERPROFILE%\Documents\LLM Wiki`.
- [ ] Transactions: a successful flexible apply leaves the manifest `committed`; an injected failure restores snapshots and leaves `rolled_back`; a stale `prepared` transaction is recovered before the next apply.

## 4. Optional live acceptance and release record

Live acceptance is a separate, explicit operation. Back up source DBs, vault/data, runtime configs, plugins, user hooks and marketplace settings first. Follow [operations](OPERATIONS.md); record which live checks were performed and which were omitted.

- [ ] Review actual paths before any installer overwrite, `diagnose-codex --fix`, Windows bootstrap or gateway restart. These actions write files or interrupt runtime sessions.
- [ ] Review/trust the Codex hook in `Codex app -> Settings -> Hooks` (CLI /hooks is the alternate path); hook trust is separate from Full Access, approval mode and sandbox settings. Verify actual execution without a trust bypass. Confirm Hermes plugin enablement, context-engine selection and tool availability when Hermes is in scope.
- [ ] If linting a real vault, set `WIKI_PATH` explicitly and run `lint-wiki --project-root '<PROJECT_ROOT>' --report-id release-check --fail-on-issues`; this reads the vault but writes reports under ACS `data/exports/lint/`.
- [ ] Keep release notes accurate: separate fixture tests, wheel checks, isolated smoke, docs review and live runtime evidence. Include failures/skips and unresolved limitations; never carry forward old numerical baselines as current proof.

## 5. Local #38 candidate record · 2026-12-23

For the later stabilization build see section 6. The two local wheels share a version and have different hashes.

Working tree based on `703bacf` with #37 and #38, version 0.2.3. Unpublished wheel `agent_context_substrate-0.2.3-py3-none-any.whl` (476,731 bytes), SHA-256 `5b98d8b509da815b6beefbca03a49bcf2ec3e3728252efd3425a830a047d7d00`. This identifies the local artifact only. Use the [pilot runbook](MIGRATION.ko.md) for cutover and recovery.

| Environment or stage | Observed result | Pending evidence / default |
|---|---|---|
| Local Windows, Python 3.13 | Full pytest 934 passed, 16 skipped (symlink privileges, missing zstandard and Hermes runtime). Ruff and whitespace checks passed. Chrome desktop/mobile 2 passed. | Does not establish Windows CI support. |
| Windows CI / Ubuntu CI | Neither ran against this unpublished candidate. | Both pending, including POSIX link behavior. |
| Wheel, Windows Python 3.12.10 | Fresh install and 0.2.1 (`e50c777`) upgrade both passed. Metadata, entry points, 161 package files including hook assets matched. Old wheel vs candidate correctly failed comparison. | No live install or distribution upload. |
| Codex | Temporary plugin, marketplace, cache, reinstall settings preservation passed. Synthetic Stop, real worker finalize subprocess, next-session brief selection, scoped search and exact message expansion passed. | Actual app Stop and trust flow unverified. Heuristic fixture, wiki publication off. |
| Claude Code | Temporary configuration, marketplace staging and guarded hook launch passed. | Real app Stop, follow-up session and evidence unverified. |
| Hermes | Isolated sample DB, plugin/context engine, finalize, retrieval and lint passed. | Live gateway, auxiliary model and live recovery unverified. |
| Integrity and recovery | Interrupted copy and comparison resumed. Changed source, duplicate or foreign evidence, missing recovery and stale wiki fingerprint blocked. Rollback, post-cutover approvals, replay and reactivation preserved fixture bytes, IDs, edits and withdrawal rules. Shared vault no longer returns retired backup Markdown. | No production corpus loss rate measured. Rollback changes routing only. Wiki restore requires an explicit post-change fingerprint. |
| Failures and costs | Windows socket abort on rejected UI requests reproduced once in 300 attempts. Bounded body handling yielded 0 aborts in 1,000 repeats. Migration comparison made no model calls. | No live fault rate, 7-day cost or latency results. No default budget or publishing changes. |
| Quality | Query overlap and source identity checked on synthetic records. | Human relevance, 10-task UI timing and error rates, wiki review scores, and real recovery quality remain pending. No global search cutover or write UI. |

Reproduction commands below use disposable environments. Run each candidate installation from outside the checkout. Replace placeholders with absolute paths. Successful commands returned zero. Run `git archive --format=zip --output=<old.zip> e50c777`, extract into a separate directory, then build the previous wheel with the same wheel command. Use one new environment per scenario and install the previous wheel only for the upgrade case.

```text
python -m pip wheel --no-deps --wheel-dir <dist> <source>
python -m venv <env>
<env-python> -m pip install --no-index --no-deps <previous-wheel>
<env-python> -m pip install --no-index --no-deps --upgrade <candidate-wheel>
<env-python> -I <source>/scripts/verify_install.py --source <source>
<env-python> -I -m agent_context_substrate.cli --help
<env-cli> --help
```

From the checkout with the development dependencies installed, run the following. The isolated host checks in section 3 still need separate live acceptance under section 4 before support claims.

```text
python -m pytest -q -rs -p no:cacheprovider
python -m pytest -q tests/test_migration.py tests/test_migration_snapshot.py tests/test_migration_compare.py
uv run --no-project --with playwright --with pytest python -m pytest tests/browser_ui.py -q
uv run --no-project --with ruff ruff check src tests scripts/verify_install.py
git diff --check
```

## 6. Isolated stabilization run · 2026-12-23

Unpublished working tree, same version 0.2.3. Built with `uv build --wheel --out-dir dist/stabilized --quiet`. SHA-256 `b5c19eb964c1543b8bdea95e726a93b09deaac3df2a5772a128a2a4395ce5d3a` (478,894 bytes). Keep separate from section 5.

- Windows Python 3.13, `python -m pytest -q -rs -p no:cacheprovider` exited 0 with 961 passed and 15 skipped (symlink privileges and missing Hermes). The initial asset check caught bytecode and its cache directory from an isolated Claude hook import. Removed both and reran with bytecode writes disabled. Ruff passed.
- Ubuntu 24.04 WSL2, Python 3.11.15 and 3.13.13, full suite on each interpreter with 973 passed and 3 skipped (Windows-only checks and Hermes). Hosted CI pending.
- Fresh Windows Python 3.13.3 venv, wheel with `[codex]` and zstandard 0.26.0. `python -I scripts/verify_install.py` exited 0 for metadata and 161 files. Installed reader discovered 49 unique sessions with workspace metadata and opened all 49 headers including 47 compressed files.
- [Isolated validation details](LIVE_VALIDATION.ko.md) cover actual CLI hook dispatch, transcript replay, retrieval and rollback. Shared desktop settings unchanged. Live desktop, Claude Code dispatch, Hermes, human quality scoring and cost observation remain open.

## 7. Search and restricted Stop hook · 2026-12-23

Local Windows Python 3.13.3 build in `dist/search-scope/`, still 0.2.3, SHA-256 `86c3b50c2cd30db3ec427dda0bff191b2898b554c68618e745b209bbfab5f91a`. Installed in a dedicated local runtime with the Codex extra. Verified metadata and 162 files. Full Windows pytest exited 0 with 974 passed, 15 skipped (link privileges and Hermes). Ruff and whitespace checks passed. No release upload or CI run.

See [live checks](LIVE_VALIDATION.ko.md) for two CLI sessions using the real user hook registration and a local response provider. A separate negative test confirmed anonymous exclusion on the installed build. Desktop GUI and the 20-event live acceptance window remain open.

## 8. Evidence and recovery verification · 2026-12-25

Local Windows Python 3.13.3, unpublished 0.2.3 wheel in `dist/evidence-quality/`, SHA-256 `cb9ae88999d95b4f78a548f3436a53f6a59d2991cb264f0a01c4761df02f64c6`. Full pytest exited 0 with 995 passed and 15 skipped. Ruff and whitespace checks passed.

An isolated install initially reused an older wheel at the same version and path. After verifying the archive bytes, repeated with `uv run --isolated --no-project --refresh-package agent-context-substrate` and the explicit wheel. Verified metadata and 162 files in both that environment and the updated hook runtime. The previous wheel in section 7 matched the pre-update runtime. Rechecked both permitted roots, an unrelated root and the installed retrieval benchmark. One historical pre-enqueue failure remains unresolved. See [scope and quality limits](LIVE_VALIDATION.ko.md).

## 9. Request-level evidence and chronology · 2026-12-25

Windows Python 3.13.3, unpublished 0.2.3 wheel in `dist/turn-evidence/`, SHA-256 `1517f97fd190eea611bece5df4a9da6c225926b6a963f3aaa08455729a94c96f`. Full pytest passed 1,014 tests with 15 skips. Ruff and whitespace checks passed. The previous installation matched section 8. Verified 163 package files and metadata in isolation and after updating the dedicated runtime. Both approved roots passed and the parent directory and missing workspace failed the scope check.

The installed lexical and hybrid holdout runs retained 25/25 recall at five, 25/25 full recall at ten, zero forbidden results in 25 queries and 5/5 empty responses on unanswerable queries. See [replay limits and additional competing results](LIVE_VALIDATION.ko.md). No historical packets were rewritten.

## 10. Measurement attribution and conversation search · 2026-12-25

Local Windows Python 3.13.3, unpublished 0.2.3 wheel in `dist/evidence-scope/`, SHA-256 `49aa87bcb767928833ad21f385b68268154898ab5dede26e0270057ee55d6daf`. The full suite passed 1,049 tests with 15 skips (14 for Windows symlink permissions, one for Hermes). Ruff and whitespace checks passed. The previous installation matched section 9. The isolated wheel and dedicated hook runtime both passed `python -I scripts/verify_install.py` with 164 package files.

The installed CLI passed nine scoped lookups across three entry points, returned three earlier/current samples on request and opened the correct passage with adjacent requests labeled. The installed lexical and hybrid holdout runs both retained 25/25 recall at five, 25/25 full recall at ten, zero forbidden results in 25 queries and 5/5 correct abstentions. MRR was 1.00 and 0.96 respectively. Both approved folders passed the hook filter. Parent, relative and missing paths were excluded. No historical backfill or changes to collection, wiki or model settings.

See [synthetic evaluation](MEASUREMENTS.ko.md) and [separate replay results](LIVE_VALIDATION.ko.md) for the v4 to v5 compatibility check and the precision cost of widening the per-session limit.

## 11. Search quality, recovery and local upgrade · 2026-12-27

Local validation before the push, based on `703bacfe61cc6d565aa796dd3e2bf949599e4e36`. The local 0.2.3 wheel at `dist/quality-v25/agent_context_substrate-0.2.3-py3-none-any.whl` has SHA-256 `1013780e5673ccae54a3e0afe8234a5947d5203daa30ad2422f1f407d3bee560`. See the [quality measurements](QUALITY_VALIDATION.ko.md) and [restricted replay and upgrade](LIVE_VALIDATION.ko.md). The following local suites exited 0.

| Environment | Source tests | Installed wheel tests | Skips per run |
|---|---:|---:|---|
| Windows 11, Python 3.11.12 | — | 2,528 passed | 20 symbolic link permissions, 1 Hermes environment |
| Windows 11, Python 3.13.3 | 2,528 passed | 2,528 passed | Same 21 |
| Ubuntu 24.04.4 on WSL2, Python 3.11.15 | 2,544 passed | — | 5 Windows-only |
| Ubuntu 24.04.4 on WSL2, Python 3.12.3 | 2,544 passed | 2,544 passed | 5 Windows-only |
| Ubuntu 24.04.4 on WSL2, Python 3.13.13 | 2,544 passed | — | 5 Windows-only |

Early Linux runs exposed six tests per interpreter that tried to preserve the change timestamp with `os.utime`. The corrected fixture simulates a stable stamp for only the selected same-size file. The source archive includes the frozen data and their line-ending rules. A separate Windows upgrade, rollback and repeat upgrade between the section 10 and current wheels preserved four numeric passage links and six original files across index versions 5 and 17.

An earlier test run with `-I -o pythonpath=` could import the checkout because `test_agent_llm_router.py` prepended its source directory. Only the guarded reruns count in the installed column. The verifier compares the installation with the checkout, imports the installed package before collection, then checks loaded module locations in the pytest process before and after the suite. Child interpreters have their own import paths.

On Windows, `$wheel` identifies the absolute wheel path and `$exe` is the disposable Python 3.11 environment. Run from the checkout root with the same source files as the wheel.

```powershell
rtk proxy .venv/Scripts/python.exe -I -B -m pytest -q -p no:cacheprovider --tb=short
rtk proxy uv run --offline --no-project --isolated --with pytest --with "${wheel}[codex]" --python 3.13 python -I -B -X utf8 scripts/verify_install.py --pytest -q -rs --tb=short -p no:cacheprovider
rtk proxy $exe -I -B -X utf8 scripts/verify_install.py --pytest -q -rs --tb=short -p no:cacheprovider
```

On Linux the prepared environments used

```bash
.venv/bin/python -m pytest -q -rs --junitxml "$scratch/source-results.xml"
.venv/bin/ruff check src tests scripts/verify_install.py
.venv/bin/python -I -B scripts/verify_install.py --pytest -q -rs -p no:cacheprovider --tb=short --junitxml "$scratch/installed-results.xml"
```

Each Linux interpreter passed the 16 symlink cases, the pinned Hermes v1.1.1 integration at `4f19896848cf7d09d934ec99c12f1c2e6c7de6ec` with the final model call stubbed, a fresh installation smoke test and 10/10 isolated doctor checks. Windows browser tests passed on the installed package at 1380×920 and 390×844.

In isolated WSL2 profiles, Codex 0.180.0 and Claude Code 2.1.63 used local fixture responses. In the initial recovery and withdrawal checks, Codex completed 4/4 Stops and Claude 7/7. A confirmed decision reached the next same-workspace request once. An approved withdrawal removed it from subsequent context. Claude also isolated two separate workspaces. These local tests used no external model or wiki publication. Check the [CI runs for the pushed commit](https://github.com/jjuck/agent-context-substrate/actions/workflows/ci.yml?query=branch%3Amain) separately.

A separate Codex CLI run verified the actual order of 20 consecutive Stops, all 120 expected artifacts and 19/19 same-workspace handoffs. The first attempt assumed direct completion. A repeat traced all 20 replacements to updated transcripts with unchanged configuration. The desktop audit correctly excluded all 20 CLI turns.

The dedicated Windows hook interpreter was idle at each package upgrade. Metadata and 181 package files matched the final wheel. The local configuration, hook registrations, ledger and event log were checked immediately before and after the package switch. The live `diagnose-codex` check exited 1 with an unresolved historical receipt, a service-tier compatibility warning and an optional Obsidian check. Real desktop dispatch on the new wheel, human review, timed UI tasks and real token costs remain open. No public release or change to collection scope.
