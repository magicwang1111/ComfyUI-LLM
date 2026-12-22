#!/usr/bin/env python3
"""Report separate utterance inventory, audio verification, and prompt inclusion rates."""

import argparse
import json
import sys
from pathlib import Path


VERIFIED_STATUSES = {"verified", "V", "directly_verified"}


def percent(numerator, denominator):
    return round(100.0 * numerator / denominator, 2) if denominator else 100.0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()

    data = json.loads(args.manifest.read_text(encoding="utf-8"))
    utterances = data.get("utterances", [])
    errors = []
    ids = [str(item.get("id", "")) for item in utterances]
    if not utterances and not data.get("no_audible_speech", False):
        errors.append("utterances is empty; use an explicit no_audible_speech flag for silent sources")
    if any(not item_id for item_id in ids):
        errors.append("every utterance needs a non-empty id")
    if len(ids) != len(set(ids)):
        errors.append("utterance IDs are not unique")

    expected = [item for item in utterances if item.get("should_include", True)]
    inventoried = [item for item in utterances if item.get("inventoried", True)]
    verified = [item for item in inventoried if item.get("audio_status") in VERIFIED_STATUSES]
    included = [item for item in expected if item.get("included") is True]

    missing = [item.get("id") for item in expected if item.get("included") is not True]
    if missing:
        errors.append("missing from final prompt: " + ", ".join(str(item) for item in missing))

    result = {
        "valid": not errors,
        "utterance_count": len(utterances),
        "inventory_rate": percent(len(inventoried), len(utterances)),
        "direct_audio_verification_rate": percent(len(verified), len(inventoried)),
        "prompt_inclusion_rate": percent(len(included), len(expected)),
        "missing_ids": missing,
        "errors": errors,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
