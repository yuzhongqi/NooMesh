#!/usr/bin/env python3
"""Bounded, read-only dream-collector entrypoint for incremental PR review -> DPO distillation."""

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from local_learning_runtime.core import Store
from local_learning_runtime.pr_distill_collector import DEFAULT_MAX_PRS, run_pr_collector


def main() -> int:
    ap = argparse.ArgumentParser(description="Incremental PR review -> DPO dream collector")
    ap.add_argument("--home", type=Path, default=Path(os.environ.get("LLR_STATE_HOME") or (Path.home() / ".local-learning-runtime")))
    ap.add_argument("--workspace", default=os.environ.get("LLR_WORKSPACE", ""))
    ap.add_argument("--provider", choices=["github", "ado"])
    ap.add_argument("--path-prefix")
    ap.add_argument("--max-prs", type=int, default=DEFAULT_MAX_PRS)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.workspace:
        print(json.dumps({"status": "ERROR", "reason": "workspace is required"}))
        return 1
    store = Store(args.home)
    try:
        out = run_pr_collector(
            store,
            args.workspace,
            provider=args.provider,
            path_prefix=args.path_prefix,
            max_prs=args.max_prs,
            dry_run=args.dry_run,
        )
        print(json.dumps(out, ensure_ascii=False))
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
