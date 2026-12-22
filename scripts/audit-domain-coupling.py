#!/usr/bin/env python3
"""Inventory domain terms in tracked code, including documentation strings and comments.

This deliberately reports potential couplings, not a count of behavioral defects.
Never inspect application data, environment files, logs or untracked workspaces.
"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
TERMS = {
    "metric": r"(?<![a-z])(?:teep|oee|sla)(?![a-z])|履约率|产线效能|准时率",
    "customer": r"yanfeng|延锋",
    "calendar": r"factory_calendar|factory_[23]shift|logistics_7d|生产日历|工厂日历|开班日|交班日|发货日|签收日",
    "roles": r"factory_code|plant_code|line_code|carrier_code|shift_code|good_racks|total_orders|报废|理论产能|停机|仓配|承运商",
}
MATCH = {k: re.compile(r, re.I) for k, r in TERMS.items()}


def area(name: str) -> str:
    if name.startswith(("examples/", "backend/tests/", "frontend/tests/", "scripts/")) or "/tests/" in name:
        return "test/tool"
    if "/domain_packs/" in name:
        return "pack"
    if re.search(r"/(?:[^/]*(?:demo|sample|fixture)[^/]*)$", name, re.I):
        return "demo"
    if name.startswith("frontend/"):
        return "ui"
    if name.startswith("backend/app/modeling/"):
        return "modeling"
    if name.startswith("backend/app/monitoring/"):
        return "monitoring"
    return "runtime"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    counts = Counter()
    files = Counter()
    for name in names:
        path = ROOT / name
        if path.suffix not in {".py", ".tsx", ".ts", ".js", ".cjs", ".mjs", ".sh", ".sql", ".yaml", ".yml", ".json"}:
            continue
        if not path.is_file() or path.is_symlink() or name == "pnpm-lock.yaml":
            continue
        group = area(name)
        files[group] += 1
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            tags = [key for key, pattern in MATCH.items() if pattern.search(line)]
            if tags:
                counts[group] += 1
                if not args.summary:
                    print(group, name, i, ",".join(tags), sep="\t")
    for group in sorted(files):
        print(f"{group}: {files[group]} files, {counts[group]} matching lines")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
