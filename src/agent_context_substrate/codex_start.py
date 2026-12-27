"""Opt-in, read-only Codex SessionStart adapter. Installation does not register this hook."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

from .codex_hook import _workspace_is_allowed
from .codex_runtime_config import load_codex_runtime_config
from .session_start import build_session_start_output


def run_codex_session_start_hook(*, payload: dict, plugin_root: Path, now: datetime | None = None) -> dict:
    """Return only Codex hook output. Fail closed without echoing input, paths or errors."""
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "SessionStart":
        return {}
    session = payload.get("session_id")
    cwd = payload.get("cwd")
    if not isinstance(session, str) or not session.strip() or not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return {}
    config = load_codex_runtime_config(plugin_root)
    if config.get("codex_session_start_enabled") is not True:
        return {}
    root = config.get("project_root")
    if not isinstance(root, str) or not Path(root).expanduser().is_absolute():
        return {}
    # A legacy Stop config with no scope must not enable cross-workspace injection.
    if not str(config.get("workspace_scope") or "").strip():
        config["workspace_scope"] = "restricted"
    if not _workspace_is_allowed(config, cwd=cwd, project_root=Path(root).expanduser().resolve()):
        return {}
    config.setdefault("session_start_search_hint", False)
    output, _ = build_session_start_output(
        payload={**payload, "session_id": session.strip()}, config=config, now=now,
    )
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin-root", required=True, type=Path)
    args = parser.parse_args()
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        result = run_codex_session_start_hook(payload=payload, plugin_root=args.plugin_root)
    except Exception:
        # The agent must be able to start even if configuration or an export is corrupt.
        result = {}
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
