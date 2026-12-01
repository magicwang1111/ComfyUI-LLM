#!/usr/bin/env python3
"""Allocate an existing library script to one product; aliases share occupancy."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def resolve(catalog, script_id):
    if script_id not in catalog["scripts"]:
        raise ValueError(f"Unknown library script: {script_id}")
    seen = set()
    current = script_id
    while catalog["scripts"][current].get("alias_of"):
        if current in seen:
            raise ValueError("Catalog alias cycle")
        seen.add(current)
        current = catalog["scripts"][current]["alias_of"]
        if current not in catalog["scripts"]:
            raise ValueError("Catalog alias target missing")
    return current


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".usage-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "check", "assign"])
    parser.add_argument("--ledger", type=Path, default=ROOT / "state/script-usage.json")
    parser.add_argument("--product-id")
    parser.add_argument("--product-label")
    parser.add_argument("--script-id")
    args = parser.parse_args()
    try:
        catalog = read_json(ROOT / "references/script-catalog.json")
        if args.action != "status" and not (args.product_id and args.script_id):
            parser.error("check/assign require --product-id and --script-id")
        # A missing ledger must be initialized deliberately, not treated as no history.
        state = read_json(args.ledger)
        if args.action == "status":
            print(json.dumps(state, ensure_ascii=False, indent=2))
            return 0
        canonical = resolve(catalog, args.script_id)
        existing = state["bindings"].get(canonical)
        if existing and existing["product_id"] != args.product_id:
            print(json.dumps({"status": "conflict", "script_id": args.script_id,
                              "canonical_id": canonical, "bound_product": existing["product_id"]},
                             ensure_ascii=False))
            return 2
        if args.action == "assign":
            # Serialize cooperating writers; the lock is outside the deliverable content.
            import fcntl
            lock_path = args.ledger.with_suffix(args.ledger.suffix + ".lock")
            with lock_path.open("a", encoding="utf-8") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                state = read_json(args.ledger)
                existing = state["bindings"].get(canonical)
                if existing and existing["product_id"] != args.product_id:
                    print(json.dumps({"status": "conflict", "canonical_id": canonical,
                                      "bound_product": existing["product_id"]}, ensure_ascii=False))
                    return 2
                if not existing:
                    state["products"].setdefault(args.product_id, {
                        "label": args.product_label or args.product_id,
                        "note": "Product identity must be checked against references by the author."})
                    state["bindings"][canonical] = {
                        "product_id": args.product_id,
                        "source_script_id": args.script_id,
                        "first_used_at": datetime.now(timezone.utc).isoformat(),
                        "origin": "allocation"}
                    atomic_write(args.ledger, state)
        print(json.dumps({"status": "already_bound" if existing else
                          ("assigned" if args.action == "assign" else "available"),
                          "canonical_id": canonical, "product_id": args.product_id}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError) as exc:
        print(f"Usage ledger error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
