"""Summarize local latency traces without reading or exporting screenshots."""
import argparse
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path


def summarize(rows):
    phases = defaultdict(list)
    slow = []
    for row in rows:
        if "wall_ns" not in row:
            continue
        phases[row["phase"]].append(row["wall_ns"] / 1e9)
        if row["wall_ns"] >= 20_000_000_000 and row["phase"] == "ocr_inference":
            slow.append({key: row.get(key) for key in (
                "call_id", "parent_id", "frame_id", "room", "shape", "engine", "cache",
                "wall_ns", "process_cpu_ns", "resources_after", "frame_file",
            )})
    result = {}
    for phase, values in phases.items():
        values.sort()
        result[phase] = {"count": len(values), "p50_seconds": statistics.median(values),
                         "p95_seconds": values[math.ceil(len(values) * .95) - 1],
                         "max_seconds": values[-1]}
    return {"phases": result, "slow_inference": slow,
            "note": "Phase times are nested and cannot be added. Native queue time is unavailable."}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    rows = []
    for path in sorted(args.directory.glob("*.jsonl")):
        with path.open(encoding="utf-8") as source:
            for line in source:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    print(json.dumps(summarize(rows), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
