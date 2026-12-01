"""Atomically rebuild a legacy JSON K-line cache from its valid msgpack sibling."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from api.services.disk_cache import read_cache


def rebuild(path: Path) -> dict[str, object]:
    logical = path.resolve()
    cached = read_cache(str(logical))
    if cached is None:
        raise RuntimeError(f"no_valid_cache_source: {logical}")
    payload, meta = cached
    parent = logical.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{logical.name}.", suffix=".tmp", dir=str(parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, logical)
    finally:
        try:
            if os.path.exists(temp_name):
                os.remove(temp_name)
        except OSError:
            pass
    with logical.open("r", encoding="utf-8") as handle:
        rebuilt = json.load(handle)
    items = rebuilt.get("items") if isinstance(rebuilt, dict) else None
    return {"path": str(logical), "source_format": meta.get("format"), "item_count": len(items) if isinstance(items, list) else None}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    print(json.dumps(rebuild(args.path), ensure_ascii=False))


if __name__ == "__main__":
    main()
