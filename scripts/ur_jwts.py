#!/usr/bin/env python3
"""把 ur_instant.py 产出的 accounts.jsonl 转成 `jwt:<jwt>` 行（给 ur_socks.sh 用）。"""
import json
import sys
from pathlib import Path

path = Path(sys.argv[1] if len(sys.argv) > 1 else "ur_accounts.jsonl")
if not path.exists():
    sys.exit(0)
for line in path.read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line:
        continue
    try:
        rec = json.loads(line)
    except Exception:
        continue
    jwt = rec.get("jwt") or ""
    if jwt:
        print(f"jwt:{jwt}")
