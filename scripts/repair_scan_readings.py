#!/usr/bin/env python3
"""Correct stored Concept2 screens and rebuild streaks.

Reads each scan's saved OCR text again. Fixes the summary split, work
meters, work time, and piece type on the scan and on the workout it
already created. Then rebuilds each athlete's streak from their logged days.

    python scripts/repair_scan_readings.py
    python scripts/repair_scan_readings.py --dry-run
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts import ocr_processor  # noqa: E402


def main() -> int:
    dry_run = "--dry-run" in sys.argv
    result = ocr_processor.repair_stored_readings(dry_run=dry_run)
    if result.get("error"):
        print(result["error"], file=sys.stderr)
        return 1
    prefix = "would update" if dry_run else "updated"
    scans = result.get("scans") or []
    if not scans:
        print("No stored screens needed a new reading.")
    for item in scans:
        piece = item.get("piece_label") or item.get("workout_key") or "—"
        print(
            f"{prefix} scan #{item['scan_id']}: "
            f"{item.get('distance_meters')}m {item.get('split_seconds')} "
            f"{piece} ({item.get('duration_seconds')}s)"
        )
        if item.get("workout"):
            print(f"  {item['workout']}")
    for note in result.get("log_errors") or []:
        print(note, file=sys.stderr)
    if result.get("logged"):
        print(f"Logged {result['logged']} scan(s) that had no workout yet.")
    streaks = result.get("streaks") or []
    if not streaks:
        print("Streaks already match logged days.")
    for item in streaks:
        print(
            f"{prefix} streak {item['username']}: "
            f"{item['previous']} -> {item['streak']} (through {item['last']})"
        )
    return 1 if result.get("log_errors") else 0


if __name__ == "__main__":
    sys.exit(main())
