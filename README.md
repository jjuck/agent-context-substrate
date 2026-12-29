https://github.com/user-attachments/assets/80d7ef10-3f25-4326-b252-558b0b4d26e5

# Agent Context Substrate

**Keep decisions, progress, and source evidence from Hermes, Codex, and Claude Code conversations so the next task can resume with useful context.**

![Status](https://img.shields.io/badge/status-alpha-orange) ![Python](https://img.shields.io/badge/python-3.11%2B-blue) [![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

[한국어](README.ko.md) · [Quick start](#quick-start) · [User guide](docs/USER_GUIDE.en.md) · [Claude Code](docs/CLAUDE_CODE_SETUP.md) · [Interactive architecture](https://jjuck.github.io/agent-context-substrate/site/)

ACS is a local Python package and CLI. It reads Hermes `state.db`, Codex thread metadata and rollout JSONL, or Claude Code transcripts, then writes reusable context packets and recovery briefs. Codex source files are read-only inputs; generated artifacts stay under the configured project's `data/` directory.

## Architecture

[![ACS architecture: session capture, local artifacts, search and recovery](docs/site/preview.png)](https://jjuck.github.io/agent-context-substrate/site/)

**Click the image to explore the diagram.** Nodes link to source evidence; the viewer supports zoom, themes, and export. The diagram reflects source revision [`ea83152`](https://github.com/jjuck/agent-context-substrate/commit/ea83152d01dccecf359164971de8e592cad577f3). It is a static architecture snapshot, not a live runtime monitor.

## What it does

See the [quality report (Korean)](docs/QUALITY_VALIDATION.ko.md) for retrieval and recovery results, how to reproduce them, and the remaining live and human checks.

Run `agent-context-substrate ui` after installation to open the read-only local console. Inspect task evidence, wiki proposals, collection failures and model usage. See the [console guide (Korean)](docs/LOCAL_UI.ko.md).

Use `migration prepare` to compare project search on an isolated copy before cutover. Only `search-knowledge --rollout-project` follows the switch. See the [migration and rollback guide (Korean)](docs/MIGRATION.ko.md) and [release checks](docs/RELEASE_CHECKLIST.md).

- Exports sessions with provenance and builds rule-based summaries, `ContextPacket` JSON/Markdown, and recovery briefs.
- Provides read-only lexical retrieval over wiki pages, packets, recovery artifacts, and topic maps. Raw-message retrieval is optional.
- Integrates with Codex through a non-MCP plugin. The Stop hook only enqueues a durable job (`trigger_strategy=hook-enqueue`, SQLite queue under `data/index/`); a singleton `codex-worker` finalizes it with retries, dead-letter state, and rollout-fingerprint checks. `codex-watch` remains an explicit recovery/backfill tool.
- Integrates with Claude Code through a plugin Stop hook, the same durable queue and worker flow (`claude-status`, `claude-jobs`, `claude-worker`); see the [Claude Code setup](docs/CLAUDE_CODE_SETUP.md).
- New Codex installs summarize with an isolated `codex exec` (`summary_mode=auto`, heuristic fallback) and apply judge-gated flexible wiki writes (`wiki_auto_mode=apply-flexible`, root-level `<Title>.md` pages); a failed or low-confidence judge leaves a review-required proposal instead of writing.
- Integrates with Hermes through session-finalize hooks and a context engine for recovery loading and request-time search tools.
- Offers optional V2 summaries, structured atoms, promotion review, and wiki patch proposals.

For Hermes and standalone commands the default is **`packet-only`**: generated artifacts remain outside the human-facing Obsidian wiki, and wiki writes require explicit promotion or patch application. New Codex installs opt into judge-gated `apply-flexible` writes as described above. V2/LLM summarization is opt-in; the standalone CLI rejects `agent-llm`/`hybrid`; these modes require an injected router through a host integration or core API.

## Quick start

Requires **Python 3.11+** and Git. This is alpha software; consult the guides before using a live session store or wiki.

### Windows + Codex

```powershell
git clone https://github.com/jjuck/agent-context-substrate.git
cd agent-context-substrate
powershell -ExecutionPolicy Bypass -File .\scripts\setup-codex-windows.ps1
.\.venv\Scripts\agent-context-substrate.exe doctor-codex --fail-on-issues
.\.venv\Scripts\agent-context-substrate.exe config-codex paths
```

The script prints the selected paths before setup. Generated artifacts use the checkout as `project_root`, which is an artifact root and not a workspace boundary: new installs use `workspace_scope="all"`, so any Codex workspace can finalize on Stop (use `workspace_scope="restricted"` with `allowed_workspace_roots` for an allowlist). The wiki root is the portable default template `%USERPROFILE%\Documents\LLM Wiki` unless `--wiki-root` or `AGENT_CONTEXT_SUBSTRATE_WIKI_ROOT` / `WIKI_PATH` overrides it. The bootstrap installs ACS from `-ProjectRoot`, so that path must be an ACS checkout.

Setup also registers the plugin with `codex plugin add agent-context-substrate@personal` when a usable Codex CLI exists (it may show under `Personal` or `Created by you`) and pins a detected direct `codex.exe` as `codex_cli_command`. The default Stop hook is the bundled plugin hook; `--install-user-hook` switches to `~/.codex/hooks.json` and disables the bundled one, so exactly one trigger runs.

Installed hooks must still be reviewed and trusted: restart Codex and use **Codex app -> Settings -> Hooks** (CLI /hooks is the alternate path). Hook trust is separate from Full Access, approval mode, and sandbox settings. `doctor-codex` confirms files, registration, and configuration, not runtime hook trust; `doctor-codex --summary-smoke` also exercises the Codex summary CLI, and `codex-status` shows the queue and worker. See the [Windows setup guide](docs/WINDOWS_CODEX_APP_SETUP.md) for path selection, trust review, prerequisites, and recovery.

### Claude Code

```bash
agent-context-substrate setup-claude --project-root . --yes
agent-context-substrate claude-status
```

Then install the plugin from the bundled local marketplace inside `claude`. See the [Claude Code setup](docs/CLAUDE_CODE_SETUP.md) for the plugin install commands, desktop-app `settings.json` route, config keys, and recovery commands.

### Portable package setup

```bash
git clone https://github.com/jjuck/agent-context-substrate.git
cd agent-context-substrate
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
agent-context-substrate --help
```

On Windows, use `.venv\Scripts\python.exe -m pip install -e .` and `.venv\Scripts\agent-context-substrate.exe --help` after creating the venv.

For compressed Codex transcripts (`.jsonl.zst`) on Python 3.11–3.13, run `python -m pip install -e ".[codex]"` from the checkout. Check existing evidence on a copy before re-exporting sessions with newly supported process outputs.

Then follow the [user guide](docs/USER_GUIDE.en.md) for Hermes asset installation and activation, portable Codex setup, or manual capture. Installing the package alone does not activate an agent integration.

## Everyday commands

Replace placeholder paths and IDs before running; `project_root` is the generated-artifact root.

```bash
# Inspect Codex source and installation status.
agent-context-substrate codex-status --codex-home '<CODEX_HOME>'

# Capture one Codex thread without MCP.
agent-context-substrate codex-finalize \
  --thread-id '<THREAD_ID>' --codex-home '<CODEX_HOME>' \
  --project-root '<PROJECT_ROOT>' --wiki-root '<WIKI_ROOT>'

# Inspect or recover durable Stop-hook jobs.
agent-context-substrate codex-jobs list --status dead_letter

# Find where prior work stopped; results include hit IDs for expand-hit.
agent-context-substrate search-knowledge \
  --query 'next steps' --mode recovery \
  --project-root '<PROJECT_ROOT>' --wiki-root '<WIKI_ROOT>'
```

Use `<command> --help` for the current flags. The [user guide](docs/USER_GUIDE.en.md) covers Hermes capture, search expansion, V2 summaries, and review-first wiki changes.

## Documentation

The [documentation map](docs/README.md) groups setup, operations, validation records and design history.

| Need | Document |
| --- | --- |
| Install, capture, retrieve, and review wiki updates | [English user guide](docs/USER_GUIDE.en.md) / [한국어](docs/USER_GUIDE.md) |
| Windows Codex setup and hook trust | [English setup](docs/WINDOWS_CODEX_APP_SETUP.md) / [한국어](docs/WINDOWS_CODEX_APP_SETUP.ko.md) |
| Claude Code setup | [English](docs/CLAUDE_CODE_SETUP.md) / [한국어](docs/CLAUDE_CODE_SETUP.ko.md) |
| Interactive architecture | [docs/site](docs/site/index.html) |
| Runtime flow, artifacts, and adapter limits | [Pipeline](docs/PIPELINE.md) |
| Diagnostics, backups, and recovery | [Operations](docs/OPERATIONS.md) |
| Reproducible release checks | [Release checklist](docs/RELEASE_CHECKLIST.md) |
| Version history | [Changelog](CHANGELOG.md) |

## Development

In an activated environment:

```bash
python -m pip install -e '.[dev]'
python -m pytest -q
python -m ruff check .
git diff --check
```

Report results with the revision and platform tested. Historical test counts or a previous live installation do not verify a new checkout. Live integration smoke checks require explicit session and installation roots; see the release checklist.

## Privacy and limitations

- Session databases, rollouts, exports, and summaries can contain private conversations, tool output, credentials, and local paths. Do not commit them.
- `.gitignore` excludes the standard generated-artifact locations, not every possible report name or custom output path; review staged files before publishing.
- Search is local and lexical, not a hosted vector database. LLM summary safety options reduce input exposure but do not guarantee removal of every secret.
- Codex workers run read-only with `approval_policy=never` and hooks disabled; wiki writes are serialized and guarded by rollout fingerprints and transactions.
- Hermes, local Codex, and Claude Code are the packaged integrations. Other agents require adapters. Hermes must reload updated plugin/context-engine modules.
- Hook installation, hook trust, successful execution, and artifact quality are separate checks. Review wiki proposals before applying them.

Licensed under [MIT](LICENSE).
