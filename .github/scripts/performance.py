"""Compare like-for-like desktop medians. Hosted machine load can vary, so warn on regressions."""
import json
import os
from pathlib import Path

current = json.loads(Path("timing.json").read_text())
baseline = Path("previous-timing.json")
previous = json.loads(baseline.read_text()) if baseline.exists() else {}
with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as report:
    print("### Desktop timings · median of 3, ms\n\nStage | Previous | Current | Change\n---|---:|---:|---:", file=report)
    for name, ms in current.items():
        old = previous.get(name)
        delta = f"{(ms / old - 1):+.1%}" if old else "—"
        print(f"{name} | {old or '—'} | {ms} | {delta}", file=report)
        if old and ms > old * 1.25 and ms - old > 10:
            print(f"::warning::{name} took {ms} ms ({delta})")
baseline.write_text(json.dumps(current))
