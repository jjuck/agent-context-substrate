# Windows Codex App Setup

[한국어](./WINDOWS_CODEX_APP_SETUP.ko.md) · [README](../README.md) · [User guide](./USER_GUIDE.en.md) · [Operations](./OPERATIONS.md)

Use this guide to install ACS, review hook trust, and diagnose local setup. ACS reads Codex session sources read-only and writes derived artifacts under its configured project root. Daily search, manual finalize, and optional wiki updates are in the [User guide](./USER_GUIDE.en.md); artifact behavior is in [Pipeline](./PIPELINE.md).

## 1. Choose paths and scope

| Item | Default / example |
| --- | --- |
| Codex home | `%USERPROFILE%\.codex` |
| Codex metadata | `<CODEX_HOME>\state_5.sqlite` |
| Codex rollouts | `<CODEX_HOME>\sessions\...\rollout-*.jsonl` |
| Ordinary Codex workspace | `%USERPROFILE%\Documents\Codex`; need not contain the ACS checkout |
| ACS project root | Cloned `agent-context-substrate` checkout |
| ACS artifacts | `<PROJECT_ROOT>\data\...` |
| Durable queue / worker status | `<PROJECT_ROOT>\data\index\codex_jobs.sqlite3` / `codex_worker_status.json` |
| LLM Wiki | `%USERPROFILE%\Documents\LLM Wiki` (portable default template; `--wiki-root` overrides) |
| Installed plugin | `<CODEX_HOME>\plugins\agent-context-substrate` |
| Plugin registry | `agent-context-substrate@personal` in `codex plugin list` (may appear under `Personal` or `Created by you`) |
| User hook (explicit opt-in) | `<CODEX_HOME>\hooks.json` |

`project_root` stores the ACS artifacts. New installations use `workspace_scope="all"` and can process Stops from all ordinary Codex workspaces. With `workspace_scope="restricted"`, eligible folders include `project_root`, the additional entries in `allowed_workspace_roots` and their subfolders. Manual exports and the separate watcher have their own selection rules.

Restricted hooks check the Stop working directory and the original transcript's `session_meta.id` and `session_meta.cwd`. A missing transcript produces `thread_not_found`. A missing owner or mismatched ID causes a skip. The worker rechecks the selected source before export. If a resumed conversation has a recorded `turn_context.cwd` outside the allowed folders, ACS skips the entire export. Windows drive paths and UNC shares may also use their extended-length spellings. The scope check resolves redirects before comparing the locations.

The wiki root resolves from `AGENT_CONTEXT_SUBSTRATE_WIKI_ROOT`, then `WIKI_PATH`, then the installed `local_config.json["wiki_root"]`, then `%USERPROFILE%\Documents\LLM Wiki`. Setup stores the template rather than a username-bound path unless `--wiki-root` is explicit.

Keep the ACS checkout and its `.venv` available: this is an editable install, and the installed hook references the configured Python/project paths. Moving or deleting them requires updating the configuration/install.

## 2. Check prerequisites

Use Python 3.11+, Git, PowerShell, and a Codex runtime with local session files. Obsidian is optional. The bootstrap checks command availability; finding `py` or `python` alone does not establish the selected interpreter version or a working Codex GUI hook. Codex stores archived and older rollouts zstd-compressed (`*.jsonl.zst`); to read them, the hook's Python needs Python 3.14+ or the `zstandard` package (`python -m pip install zstandard`). Without it ACS skips those threads.

| Tool | Bootstrap opt-in |
| --- | --- |
| Python | `-InstallMissingTools`, winget `Python.Python.3.13` |
| Git | `-InstallMissingTools`, winget `Git.Git` |
| Obsidian | `-InstallObsidian`, winget `Obsidian.Obsidian` |
| Codex app/CLI | Install separately; bootstrap does not install it |

On some machines plain `codex` resolves to an npm shim (`%APPDATA%\npm\codex.ps1` or `codex.cmd`) rather than the Windows Codex app CLI. The setup script and `doctor-codex` list every PATH candidate plus the direct `codex.exe` locations under `%LOCALAPPDATA%\Programs\OpenAI\Codex\bin` and `%LOCALAPPDATA%\OpenAI\Codex\bin`. When a direct `codex.exe` is found, `setup-codex` pins it as `codex_cli_command` in `local_config.json`, so `summary_mode=auto` does not depend on PATH ordering.

After installing tools, a new terminal may be needed to refresh PATH. The script prefers `py -3` when creating `.venv`; check the resulting interpreter if multiple Python versions are present.

## 3. Install from PowerShell

Use the repository's [setup script](../scripts/setup-codex-windows.ps1):

```powershell
git clone https://github.com/jjuck/agent-context-substrate.git agent-context-substrate
cd agent-context-substrate
powershell -ExecutionPolicy Bypass -File .\scripts\setup-codex-windows.ps1 -CheckOnly
```

`-CheckOnly` exits before ACS setup. Run it **without** install switches for prerequisite inspection only: tool handling occurs before that exit, so combining it with install switches can install missing system tools.

Install ACS with the displayed default paths:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup-codex-windows.ps1
```

For another wiki or Codex home, supply `-WikiRoot` and `-CodexHome`; `-ProjectRoot` selects the ACS checkout used for editable installation and artifacts; it must contain the ACS package, so this bootstrap option cannot simply point to an unrelated repository to capture its sessions. To opt into installing missing tools:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup-codex-windows.ps1 -InstallMissingTools -InstallObsidian
```

The script creates `.venv`, upgrades pip, installs ACS with `pip install -e .`, and runs `setup-codex --yes` with explicit paths. Setup initializes the wiki, installs plugin/config with its bundled hook, registers a personal marketplace/cache entry, registers the plugin with Codex when a usable CLI exists, and runs local diagnostics. `--yes` accepts setup choices; it does not grant hook trust.

If `doctor-codex` reports `codex_plugin_registered=missing`, the plugin files exist but Codex does not consider the plugin installed. Run the registration manually:

```powershell
codex plugin add agent-context-substrate@personal --json
```

New installs write these defaults to the installed `local_config.json`:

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

With `hook-enqueue`, the Stop hook only records a durable job in `data/index/codex_jobs.sqlite3`, starts an opportunistic singleton `codex-worker`, and returns quickly. The worker runs the finalize pipeline (isolated `codex exec` summary with heuristic fallback, then a flexible wiki patch gated by the write judge). Jobs are latest-wins per thread, use leases and retry backoff, and end in dead-letter state when exhausted. The worker re-checks the rollout fingerprint before processing and before any wiki write. Only new Stop events are queued; installation does not backfill history. If the judge is unavailable or scores below `wiki_auto_min_score`, ACS leaves a review-required proposal and does not write the vault.

In 0.2.2, installation selects one Stop trigger. `setup-codex`, the wizard, and diagnostic repair default to the bundled plugin hook, avoiding a global ACS user-hook entry. Both `setup-codex` and direct `install-codex-plugin` accept `--install-user-hook` to explicitly select the user hook and disable the bundled hook in installed copies. `setup-codex --no-user-hook` remains a compatibility option for the bundled default and cannot be combined with `--install-user-hook`. Switching back removes only ACS handlers from user hooks. Other handlers are preserved. Doctor reports `codex_user_hook_installed=not-required` when the bundled hook is installed. The watcher remains a separately started fallback.

The Windows bundled command reads `PLUGIN_ROOT` inside Python instead of using shell-specific `%PLUGIN_ROOT%` expansion. Marketplace caches use the manifest version; older cached versions remain available to running hosts. After reinstalling, refresh/reinstall the personal plugin in Codex and inspect the loaded version and hooks before removing any old cache.

For direct reinstallation of an existing personal-marketplace setup, always repeat `--personal-marketplace-root '<MARKETPLACE_ROOT>'`. The installer rejects an omitted root before changing files, so a mode switch cannot disable the user hook while leaving the registered plugin copy stale. `setup-codex` supplies its selected marketplace root automatically.

For interactive path review after the CLI is available:

```powershell
.\.venv\Scripts\agent-context-substrate.exe setup-codex-wizard
```

To preview ACS setup actions without writing setup files:

```powershell
.\.venv\Scripts\agent-context-substrate.exe setup-codex --dry-run
```

## 4. Inspect installation separately from runtime

Run from the ACS checkout:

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

Change these variables if you chose custom paths. `config-codex paths` displays paths calculated from arguments/defaults; `config-codex show` reads the installed `local_config.json`. Compare both rather than assuming displayed paths came from installed configuration.

`doctor-codex` checks local files, configuration consistency, interpreter version, and data-directory writability. Required failures produce a nonzero exit with `--fail-on-issues`; warnings can coexist with `ok=True`. Its `hook_support` result reflects an ACS capability assumption, and `hook_primary_installed` checks hook files. Neither proves that Codex loaded, enabled, trusted, or executed the hook. Source metadata availability and runtime behavior need separate inspection.

Also read `codex_plugin_registered` and, in restricted mode, `codex_hook_recent_workspace_skips` (recent Stops outside `allowed_workspace_roots`). `codex-status` reports `trigger_strategy`, the queue path and counts (`queued`, `leased`, `retry`, `dead_letter`), oldest pending age, and the worker's status, heartbeat age, and last error; an `idle` worker with no pending jobs is normal.

The `auto` summary path needs a working Codex CLI. Verify it with the opt-in smoke, which calls the signed-in Codex runtime:

```powershell
& $AcsCli doctor-codex --summary-smoke --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki
```

If doctor reports `service_tier="default"` in `%USERPROFILE%\.codex\config.toml`, remove that line or use a supported value such as `fast` or `flex`; omitting it gives standard speed.

## 5. Enable and trust the hook

ACS ships the default `hooks/hooks.json` under the plugin directory. Official [plugin packaging documentation](https://developers.openai.com/plugins/build/plugins) describes default hook discovery. Discovery and plugin installation/enabling do not grant trust to non-managed command hooks.

Confirm the ACS plugin is enabled in your Codex runtime, then restart Codex. Review the hook in the app first: open **Codex app -> Settings -> Hooks**, find the `agent-context-substrate` Stop hook, check that its command points at the installed ACS hook, and trust it. The button label varies by build (Trust, Allow, Enable, or `Trust all and continue` in the "Hooks need review" prompt). CLI /hooks is the alternate path: run `codex` and enter `/hooks` as described in the official [hooks documentation](https://developers.openai.com/docs/hooks); if `codex` is an npm shim, use the direct path reported by setup or doctor.

Review the command/path associated with `agent-context-substrate`, `codex_stop_finalize.py`, and `Queueing Codex finalize job for Agent Context Substrate`. An installing agent should ask you before trusting the hook on your behalf.

Full Access, sandbox settings, and approval mode are separate from hook trust. Review may be required again when hook definitions or commands change, including after reinstall/repair. ACS setup does not bypass this step. If the runtime lacks a hook review surface or misses Stop events, use manual finalize or the watcher.

To verify actual execution, observe a Stop event for a thread inside the configured scope and inspect its packet/recovery/ledger artifacts. Installed files or a healthy doctor report alone are insufficient evidence. In `data/index/codex_hook_events.jsonl`, `enqueued` means the hook recorded a job, `finalized` means the worker finished it, and `skipped` means no processing occurred. Events include the plugin root, script path and launcher Python to distinguish installations. An outside-scope skip (restricted mode) can appear as a successful hook run in Codex. The Codex UI label may still read `Running Stop hook: Finalizing Codex thread into Agent Context Substrate`; under `hook-enqueue` it covers only the enqueue handoff, so also check `codex-status` until pending jobs return to zero.

A `retry` or `dead_letter` job is not a successful result. Inspect and recover it:

```powershell
& $AcsCli codex-jobs list --status dead_letter
& $AcsCli codex-jobs retry --job-id '<ID>'
```

Then drain with the `next_command` that `codex-jobs retry` prints.

### Optional Codex SessionStart recovery

To add a recovery brief when Codex starts a new session, set `"codex_session_start_enabled": true` in the installed ACS `local_config.json`. Use the JSON boolean `true`. If the plugin copy points to a canonical config, edit that canonical file. Set `"workspace_scope": "restricted"` and review `allowed_workspace_roots`. Restricted scope includes `project_root`, the additional roots, and their subfolders.

Register a `SessionStart` command hook with matcher `startup`. Use the dedicated Python executable with ACS installed and the installed plugin directory containing `local_config.json`.

```text
"<ACS_PYTHON_EXE>" -I -m agent_context_substrate.codex_start --plugin-root "<INSTALLED_PLUGIN_ROOT>"
```

ACS setup leaves registration and trust to you. Review and trust this hook separately in **Codex app → Settings → Hooks** or CLI `/hooks`. Setting `"codex_session_start_enabled": false` disables recovery through this hook.

The hook reads existing finalized artifacts and adds the newest eligible brief from the new session's working directory or a subfolder to the model context. It skips the current session and work older than 14 days by default. A historical re-export does not make old work recent when the original end time is available. Outside the allowed scope or without an eligible brief, Codex starts without recovery text by default. The hook leaves the ACS ledger and wiki intact. [Isolated CLI verification procedure (Korean)](./CODEX_CLI_SMOKE.ko.md)

## 6. Manual finalize and watcher fallback

Inspect available threads, then finalize a chosen ID:

```powershell
& $AcsCli codex-status --codex-home $AcsCodex
& $AcsCli codex-finalize --thread-id '<THREAD_ID>' `
  --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki
```

Manual processing does not require hook trust. For a one-pass watcher run:

```powershell
& $AcsCli codex-watch --once --idle-seconds 300 `
  --codex-home $AcsCodex --project-root $AcsRoot --wiki-root $AcsWiki
```

`--once` writes artifacts for eligible idle threads; it is not a dry-run. It is a recovery/backfill tool, not the queue worker, so do not run it blindly as a permanent service. The watcher scans the selected Codex home without any workspace filter, so older sessions from other projects may be exported into `$AcsRoot`. Raising `--idle-seconds` delays recently modified sessions but still permits older ones. `processed=0` means no eligible unprocessed threads were processed; it does not prove hook execution. Omit `--once` to keep polling; stop with Ctrl+C.

## 7. Diagnose, repair, and open the wiki

| Symptom | Check / action |
| --- | --- |
| CLI executable missing | Inspect `.venv` Python and pip output; confirm Python 3.11+ |
| Required doctor check fails | Read the named check and confirm explicit project/wiki/Codex paths |
| Doctor is healthy but no automatic packet | Check plugin enablement, hook trust, Stop event delivery, queue/worker state in `codex-status`, and `workspace_scope` |
| `codex_plugin_registered=missing` | Run `codex plugin add agent-context-substrate@personal --json` |
| Codex source files missing | Confirm the Codex home used by your runtime contains local sessions |
| Hook stops after a move/update | Compare installed config, Python path, hook definitions, and trust |
| Obsidian has no vault | Open the chosen wiki folder as a vault manually |

For required setup failures, request local ACS repair with explicit paths:

```powershell
& $AcsCli diagnose-codex --fix --codex-home $AcsCodex `
  --project-root $AcsRoot --wiki-root $AcsWiki
```

When required checks fail, repair reruns setup for the wiki skeleton, plugin/config, bundled hook, and marketplace assets. This also switches an existing ACS user-hook installation to the bundled default while preserving other handlers. It does not fix every warning, install all missing tools, or grant trust. Review hook changes afterward.

Open `<WIKI_ROOT>` in Obsidian with `Open folder as vault` if desired. Default `packet-only` stores session outputs in ACS `data/`, while reviewed wiki patches are optional. Treat source sessions, derived artifacts, local config, and provenance as private; inspect them before sharing.
