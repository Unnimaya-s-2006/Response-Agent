#!/usr/bin/env python3
"""Batch runner invoked by data/score.py."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from agent.core import respond


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("usage: python run_tasks.py <tasks.json> <results.json>")
    tasks_path, results_path = sys.argv[1], sys.argv[2]
    with open(tasks_path, encoding="utf-8") as fh:
        tasks = json.load(fh)

    results = []
    for task in tasks:
        task_id = str(task["id"])
        replies = [respond(task_id, m["user"], m["text"]) for m in task["messages"]]
        results.append({"id": task_id, "replies": replies})

    out = Path(results_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()