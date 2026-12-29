# Documentation Map

Agent Context Substrate documentation is organized by audience. When documents disagree, use the current CLI help and the canonical documents below in this order.

## Start Here

| Need | Korean | English |
| --- | --- | --- |
| Product overview and quick start | [README.ko.md](../README.ko.md) | [README.md](../README.md) |
| Complete user guide | [USER_GUIDE.md](./USER_GUIDE.md) | [USER_GUIDE.en.md](./USER_GUIDE.en.md) |
| Windows Codex installation | [WINDOWS_CODEX_APP_SETUP.ko.md](./WINDOWS_CODEX_APP_SETUP.ko.md) | [WINDOWS_CODEX_APP_SETUP.md](./WINDOWS_CODEX_APP_SETUP.md) |
| Claude Code installation | [CLAUDE_CODE_SETUP.ko.md](./CLAUDE_CODE_SETUP.ko.md) | [CLAUDE_CODE_SETUP.md](./CLAUDE_CODE_SETUP.md) |
| Interactive architecture | [site/index.html](./site/index.html) ([published](https://jjuck.github.io/agent-context-substrate/site/)) | same |

## Maintainer References

Start with the [redesign status and remaining work (Korean)](./REDESIGN_STATUS.ko.md) for implementation evidence and open acceptance checks.

See [Wiki review and usage budgets (Korean)](./WIKI_COST_REVIEW.ko.md) for selective rewriting, recovery, review sheets and cost comparisons.

See [Episode recovery (Korean)](./EPISODE_RECOVERY.ko.md) for incremental summaries, private previews, selective replacement and verification limits.

See [Project-scoped memory pointers (Korean)](./MEMORY_POINTERS.ko.md) for task links, historical lookup and original message ranges.

See [Stop tracing, quality benchmarks and token usage (Korean)](./MEASUREMENTS.ko.md) for reproducible measurements and private review sheets.

The [ACS redesign proposal (Korean)](./plans/ACS_REDESIGN.ko.md) describes proposed work and evaluation criteria. The runtime references below describe shipped behavior.

| Document | Purpose |
| --- | --- |
| [PIPELINE.md](./PIPELINE.md) | Current runtime architecture, domain boundaries, artifacts, write transaction, and extension rules |
| [OPERATIONS.md](./OPERATIONS.md) | Operational checks, lint interpretation, incident response, and cleanup |
| [RELEASE_CHECKLIST.md](./RELEASE_CHECKLIST.md) | Release, live-install, privacy, and regression gates |
| [CHANGELOG.md](../CHANGELOG.md) | User-visible changes by release |

## Inspection and Migration

- Use the [read-only console](./LOCAL_UI.ko.md) to inspect tasks, evidence, proposals and usage.
- Follow [migration and rollback](./MIGRATION.ko.md) to compare a copy, review changes and switch search for one project.

## Validation Records

Read results with their stated builds, datasets and environments.

- [Quality evaluation](./QUALITY_VALIDATION.ko.md) identifies candidate wheels and retrieval benchmarks.
- [Isolated Codex CLI test](./CODEX_CLI_SMOKE.ko.md) follows a synthetic exchange into the next session.
- [Live validation](./LIVE_VALIDATION.ko.md) records desktop coverage and exclusions.

## Repository Layout

Keep both READMEs, the changelog, license, packaging files and lockfile at the root. [pyproject.toml](../pyproject.toml) defines the CLI and package metadata. [MANIFEST.in](../MANIFEST.in) lists source distribution inputs, including guides, scripts and test fixtures. Runtime code and bundled plugins live in [src](../src/agent_context_substrate/), setup and evaluation tools in [scripts](../scripts/), and regression cases in [tests](../tests/).

Keep the local environment (`.venv/`), build outputs (`build/`, `dist/`) and captured project data (`data/`) separate from disposable caches. Preserve candidate wheels referenced by validation records and keep private data out of version control.

## Design History

See the [architecture viewer notes](./site/README.md) for the published snapshot.

The former `spec.md`, portability notes, and implementation plans were removed in the documentation consolidation and remain in Git history. The [`plans` note](./plans/README.md) explains where to look. Current behavior is defined by code, tests, CLI help, and the maintainer references above.

## Current Defaults

- New Codex installs use `trigger_strategy=hook-enqueue` (the Stop hook only enqueues; a singleton worker finalizes), `summary_mode=auto`, `wiki_auto_mode=apply-flexible`, and `wiki_write_judge_mode=auto`. Claude Code uses the same queue-and-worker flow.
- The bundled plugin Stop hook is the default trigger; `--install-user-hook` switches to the user hook and disables the bundled one.
- The default wiki placement policy is `emergent-root`: automatic flexible writes create `<Title>.md` at the vault root.
- Folder paths are storage hints. `type`, optional `category`, `sources`, wikilinks, and MOC sections carry meaning.
- The wiki root is resolved at runtime. `%USERPROFILE%\Documents\LLM Wiki` is a portable default template, not an installed absolute-path truth.
- Missing or novel categories do not block writes in emergent mode.
- Blocking lint covers provenance and graph integrity. Language, category, and prose-quality findings are advisory.
- Manual `apply-wiki-patch` is dry-run by default. Automatic Codex writes require an approved write-judge decision and all mechanical safety checks.

## Documentation Maintenance

When changing runtime behavior:

1. Update the relevant canonical reference.
2. Update both language variants when user-facing behavior changes.
3. Update `CHANGELOG.md` for release-visible behavior.
4. Keep historical plans intact except for a status banner or link to the superseding design.
5. Verify commands against `python -m agent_context_substrate.cli --help` and focused subcommand help.
