#!/usr/bin/env python3
"""Run AWS Textract OCR on WhatsApp scans that are still unread.

Pending scans are included, including ones whose last attempt stored
"OCR error: ..." in admin_notes. Pass scan ids to read those rows only.

Prints one line per scan. Exit code is 1 when a scan fails or OCR cannot start.
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts import ocr_processor  # noqa: E402


def _print_result(scan_id: int, result: dict) -> None:
    if result.get("skipped"):
        note = result.get("note") or "no previous note"
        print(f"scan #{scan_id}: waiting ({result.get('status') or 'pending'}) — {note}")
        return
    if result.get("error"):
        print(f"scan #{scan_id}: FAILED — {result['error']}", file=sys.stderr)
        return
    split = result.get("split_seconds")
    distance = result.get("distance_meters")
    piece = result.get("piece_label") or result.get("workout_key") or ""
    user = result.get("matched_username") or "no match"
    workout = result.get("workout_id")
    logged = f" workout=#{workout}" if workout else ""
    piece_note = f" piece={piece}" if piece else ""
    print(
        f"scan #{scan_id}: status={result.get('status')} split={split} "
        f"distance={distance}{piece_note} user={user}{logged}"
    )


def main() -> int:
    print(f"python={sys.executable}")
    if len(sys.argv) > 1:
        errors = 0
        missing = ocr_processor.textract_import_error()
        if missing:
            print(missing, file=sys.stderr)
            return 1
        for raw_id in sys.argv[1:]:
            try:
                scan_id = int(raw_id)
            except ValueError:
                print(f"Invalid scan id: {raw_id}", file=sys.stderr)
                errors += 1
                continue
            result = ocr_processor.process_scan(scan_id)
            _print_result(scan_id, result)
            if result.get("error"):
                errors += 1
        return 1 if errors else 0

    result = ocr_processor.process_all_pending()
    waiting = result.get("waiting", 0)
    print(
        f"waiting={waiting} linked={result.get('linked', 0)} "
        f"processed={result['processed']} errors={result['errors']} "
        f"logged={result.get('logged', 0)}"
    )
    if result.get("blocked"):
        print(result["blocked"], file=sys.stderr)
    for item in result.get("results") or []:
        _print_result(int(item.get("id") or 0), item)
    for note in result.get("log_errors") or []:
        print(note, file=sys.stderr)
    if waiting == 0 and not result.get("blocked"):
        print("No pending or stuck scans are missing OCR text.")
    if result.get("logged"):
        print(f"Logged {result['logged']} matched scan(s) into erg_workouts.")
    return 1 if result["errors"] or result.get("blocked") else 0


if __name__ == "__main__":
    sys.exit(main())
