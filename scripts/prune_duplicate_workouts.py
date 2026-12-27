#!/usr/bin/env python3
"""Remove duplicate workouts that share a rower, day, meters, and split.

The oldest row is kept. Later copies are deleted, and any WhatsApp scan
that pointed at a deleted row is moved to the kept workout.

    python scripts/prune_duplicate_workouts.py --dry-run
    python scripts/prune_duplicate_workouts.py
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts import ocr_processor  # noqa: E402


def main() -> int:
    dry_run = "--dry-run" in sys.argv
    result = ocr_processor.prune_duplicate_workouts(dry_run=dry_run)
    if result.get("error"):
        print(result["error"], file=sys.stderr)
        return 1
    groups = result.get("groups") or []
    if not groups:
        print("No duplicate workouts share the same rower, day, meters, and split.")
        return 0
    verb = "would remove" if dry_run else "removed"
    for group in groups:
        extras = ", ".join(f"#{item}" for item in group["remove_ids"])
        print(
            f"{group['username']} {group['workout_date']} "
            f"{group['distance_meters']}m {group['split_seconds']}: "
            f"keep #{group['keep_id']}, {verb} {extras}"
        )
    print(f"{verb} {result['removed']} duplicate workout(s) in {len(groups)} group(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
