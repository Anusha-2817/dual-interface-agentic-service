"""Run every eval script and exit non-zero if any fails.

    python evals/run_all.py            # all groups
    python evals/run_all.py group_a    # one group

Each eval is a standalone script (evals/<group>/eval_*.py) that prints
PASS/FAIL lines and exits non-zero on failure. They run against a live server:
EVAL_BASE_URL (default http://127.0.0.1:8000) with EVAL_API_KEY or API_KEY.

Group B (agent): the real-LLM evals call the agent service at EVAL_AGENT_URL
(default http://127.0.0.1:8001); the FakeLLM evals run the loop in-process
against EVAL_BASE_URL/mcp and need DATABASE_URL for that server's database.
See evals/group_b/common_b.py.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVALS = ROOT / "evals"
GROUPS = ("group_a", "group_b")


def main(argv: list[str]) -> int:
    groups = argv or list(GROUPS)
    unknown = [g for g in groups if not (EVALS / g).is_dir()]
    if unknown:
        print(f"unknown eval group(s): {', '.join(unknown)}")
        return 2
    scripts = [p for g in groups for p in sorted((EVALS / g).glob("eval_*.py"))]
    results: list[tuple[str, int, float]] = []
    for script in scripts:
        rel = script.relative_to(ROOT).as_posix()
        print(f"\n### {rel}", flush=True)
        started = time.monotonic()
        code = subprocess.call([sys.executable, str(script)], cwd=ROOT)
        results.append((rel, code, time.monotonic() - started))
        if code == 2:  # server unreachable or not seeded: the rest would fail the same way
            print("stopping: the eval environment is not ready")
            break

    print("\n" + "=" * 72)
    for rel, code, secs in results:
        print(f"{'PASS' if code == 0 else 'FAIL'}  {rel}  ({secs:.1f}s)")
    failed = sum(1 for _, code, _ in results if code != 0) + (len(scripts) - len(results))
    print("=" * 72)
    print(f"{len(scripts) - failed}/{len(scripts)} eval scripts passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
