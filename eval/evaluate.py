#!/usr/bin/env python3
"""Run score.py on eval/test_set.json (or fall back to data/tasks/sample_tasks.json)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCORE_PY = REPO_ROOT / "data" / "score.py"
TEST_SET = REPO_ROOT / "eval" / "test_set.json"
SAMPLE_TASKS = REPO_ROOT / "data" / "tasks" / "sample_tasks.json"


def main() -> int:
    tasks_file = TEST_SET if TEST_SET.exists() else SAMPLE_TASKS
    print(f"Evaluating using: {tasks_file}")
    proc = subprocess.run(
        [sys.executable, str(SCORE_PY), "--tasks", str(tasks_file), *sys.argv[1:]],
        cwd=REPO_ROOT,
    )
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())