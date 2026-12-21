from __future__ import annotations

import argparse
import json
from pathlib import Path

from ..memory_pointers import import_memory, memory_index


def handle_memory_index(args: argparse.Namespace) -> int:
    root = Path(args.project_root).expanduser().resolve()
    try:
        if args.spec:
            spec = json.loads(args.spec.read_text(encoding="utf-8-sig"))
            if spec["project_id"] != args.project_id:
                raise ValueError("spec project_id must match --project-id")
            result = import_memory(root, spec)
        else:
            result = memory_index(root, args.project_id, rebuild=args.rebuild, as_of=args.as_of)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise SystemExit(f"memory-index: {exc}") from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
