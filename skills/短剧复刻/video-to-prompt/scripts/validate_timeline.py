#!/usr/bin/env python3
"""Validate the mathematical closure of a reconstruction timeline manifest."""

import argparse
import json
import math
import sys
from pathlib import Path


PROFILES = {
    15.0: [15.0],
    30.0: [30.0],
    45.0: [30.0, 15.0],
    60.0: [30.0, 30.0],
    90.0: [45.0, 45.0],
}


def close(a, b, tolerance):
    return math.isclose(float(a), float(b), abs_tol=tolerance)


def expected_profile(duration, tolerance, segmented):
    for supported, profile in PROFILES.items():
        if close(duration, supported, tolerance):
            return supported, (profile if segmented else [supported])
    return None, None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--tolerance", type=float, default=0.01)
    args = parser.parse_args()

    data = json.loads(args.manifest.read_text(encoding="utf-8"))
    errors = []
    target = float(data.get("target_duration", -1))
    supported, profile = expected_profile(target, args.tolerance, bool(data.get("segmented", False)))
    if profile is None:
        errors.append("target_duration must be one of 15, 30, 45, 60, or 90 seconds")
        profile = []

    expected_segments = []
    cursor = 0.0
    for index, length in enumerate(profile, start=1):
        expected_segments.append({"id": f"P{index}", "start": cursor, "end": cursor + length})
        cursor += length

    segments = data.get("segments") or expected_segments
    if len(segments) != len(expected_segments):
        errors.append(f"expected {len(expected_segments)} segment(s), got {len(segments)}")
    else:
        for actual, expected in zip(segments, expected_segments):
            if not close(actual.get("start", -1), expected["start"], args.tolerance):
                errors.append(f"segment {actual.get('id')} starts at {actual.get('start')}, expected {expected['start']}")
            if not close(actual.get("end", -1), expected["end"], args.tolerance):
                errors.append(f"segment {actual.get('id')} ends at {actual.get('end')}, expected {expected['end']}")

    shots = data.get("shots", [])
    if not shots:
        errors.append("shots is empty")
    else:
        shot_ids = [str(item.get("id", "")) for item in shots]
        if len(shot_ids) != len(set(shot_ids)):
            errors.append("shot IDs are not unique")
        previous_end = 0.0
        for index, shot in enumerate(shots):
            shot_id = shot.get("id", f"shot[{index}]")
            start = float(shot.get("start", -1))
            end = float(shot.get("end", -1))
            if start < -args.tolerance or end <= start:
                errors.append(f"{shot_id} has invalid interval {start}-{end}")
            if not close(start, previous_end, args.tolerance):
                relation = "gap" if start > previous_end else "overlap"
                errors.append(f"{relation} before {shot_id}: previous end {previous_end}, start {start}")
            for boundary in [item["end"] for item in expected_segments[:-1]]:
                if start < boundary - args.tolerance and end > boundary + args.tolerance:
                    errors.append(f"{shot_id} crosses fixed segment boundary at {boundary}s")
            previous_end = end
        if target >= 0 and not close(previous_end, target, args.tolerance):
            errors.append(f"last shot ends at {previous_end}, target is {target}")

    utterances = data.get("utterances", [])
    for utterance in utterances:
        item_id = utterance.get("id", "unknown utterance")
        start = float(utterance.get("target_start", -1))
        end = float(utterance.get("target_end", -1))
        if start < -args.tolerance or end <= start or end > target + args.tolerance:
            errors.append(f"{item_id} has invalid target interval {start}-{end}")
            continue
        for boundary in [item["end"] for item in expected_segments[:-1]]:
            if start < boundary - args.tolerance and end > boundary + args.tolerance:
                errors.append(f"{item_id} crosses fixed segment boundary at {boundary}s")

    result = {
        "valid": not errors,
        "target_duration": supported if supported is not None else target,
        "segment_profile": profile,
        "shot_count": len(shots),
        "utterance_count": len(utterances),
        "errors": errors,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
