"""
OCR processing for WhatsApp workout images.

Handles Concept2 PM5 erg screens and queues them into the
pending_whatsapp_scans table for admin review.

Dependencies: boto3  (pip install boto3)

Optional env vars:
  AWS_DEFAULT_REGION  — defaults to "us-east-1" if not set
"""

from __future__ import annotations

import os
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import mysql.connector

from scripts import pacing
from scripts.database import get_db_connection

# ---------------------------------------------------------------------------
# AWS Textract — lazy singleton
# ---------------------------------------------------------------------------
_textract_client = None


def textract_import_error() -> str | None:
    """None when this Python can import boto3. Otherwise the reason OCR cannot start."""
    try:
        import boto3  # noqa: PLC0415
    except ImportError:
        return (
            f"boto3 is not installed for {sys.executable}. "
            f"Run: {sys.executable} -m pip install boto3"
        )
    return None


def _get_textract_client():
    """Return a boto3 Textract client, initialised once."""
    global _textract_client
    if _textract_client is not None:
        return _textract_client

    missing = textract_import_error()
    if missing:
        raise RuntimeError(missing)

    import boto3  # noqa: PLC0415

    region = os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
    _textract_client = boto3.client("textract", region_name=region)
    return _textract_client

# ---------------------------------------------------------------------------
# Text-extraction helpers
# ---------------------------------------------------------------------------

# Concept2 PM5 split format: M:SS.d  (e.g. 1:47.3, 2:05.8)
# Realistic college-athlete range per 500 m: 1:20 (80 s) → 3:30 (210 s).
_SPLIT_RE = re.compile(r"\b([1-9]):([0-5]\d)\.(\d)\b")
_ELAPSED_RE = re.compile(r"\b(?:(\d{1,2}):)?(\d{1,3}):(\d{2})(?:\.(\d))?\b")
_INTERVAL_TIME_RE = re.compile(
    r"(\d{1,2})\s*x\s*(\d{1,3}):(\d{2})(?:\s*/\s*(\d{1,3}):(\d{2})\s*r)?",
    re.IGNORECASE,
)
_INTERVAL_DISTANCE_RE = re.compile(
    r"(\d{1,2})\s*x\s*(\d{3,5})\s*m?\b",
    re.IGNORECASE,
)
_SINGLE_DISTANCE_RE = re.compile(
    r"\b(\d{1,2},\d{3}|\d{3,5})\s*m\b",
    re.IGNORECASE,
)
_METER_TOKEN_RE = re.compile(r"\b(\d{1,2},\d{3}|\d{3,5})\b")
_REST_METERS_RE = re.compile(r"(?<![A-Za-z0-9])r\s*(\d{2,5})\b", re.IGNORECASE)
_PACE_HEADER_METERS = {500, 1500}

# Chart columns and the break-competition staple. Anything else keeps a
# piece label and is not forced onto the first chart column (10x500).
_CHART_DISTANCE_KEYS = {2000: "split_2k", 6000: "split_6k", 10000: "ten_k"}
_CHART_INTERVAL_DISTANCE = {
    (10, 500): "ten_x_500",
    (4, 2000): "four_x_2k",
    (3, 2500): "three_x_2500",
    (2, 6000): "two_x_6k_20",
}

# Common OCR confusion pairs for LCD-style digits — applied before matching
_LCD_FIXES = str.maketrans(
    {
        "O": "0",
        "l": "1",
        "I": "1",
        "|": "1",
        "S": "5",
    }
)


def _clean(raw_text: str) -> str:
    """Apply LCD-font normalisations."""
    return raw_text.translate(_LCD_FIXES)


def _prepare_ocr(raw_text: str) -> str:
    """Normalize PM5 OCR: LCD glyphs, rest-marker lookalikes, comma tenths."""
    text = raw_text or ""
    text = text.replace("×", "x").replace("\u00d7", "x")
    text = text.replace("г", "r").replace("Γ", "r")
    text = _clean(text)
    return re.sub(r"(\d):(\d{2}),(\d)", r"\1:\2.\3", text)


def _clock_seconds(hours: str | None, minutes: str, seconds: str, tenth: str | None) -> float:
    total = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
    if tenth is not None:
        total += int(tenth) / 10.0
    return float(total)


def _round_seconds(value: float) -> int:
    return int(value + 0.5)


def _format_clock(seconds: int) -> str:
    seconds = max(0, int(seconds))
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _format_meters(meters: int) -> str:
    return f"{int(meters):,}m"


def _is_header_line(line: str) -> bool:
    """Column titles. `/500m` is often read as `500m` or `1500m`."""
    low = line.lower().strip()
    if not low:
        return False
    if re.search(r"/500\s*m", low):
        return True
    if re.fullmatch(r"1500\s*m|500\s*m|/500\s*m", low):
        return True
    if "meter" in low and "time" in low:
        return True
    return low in {"time", "meter", "s/m", "spm", "/500m"}


def _splits_in(text: str) -> list[float]:
    found: list[float] = []
    for match in _SPLIT_RE.finditer(text):
        total = _clock_seconds(None, match.group(1), match.group(2), match.group(3))
        if 80.0 <= total <= 210.0:
            found.append(total)
    return found


def _elapsed_times(text: str) -> list[float]:
    found: list[float] = []
    for match in _ELAPSED_RE.finditer(text):
        total = _clock_seconds(match.group(1), match.group(2), match.group(3), match.group(4))
        if total > 210.0:
            found.append(total)
    return found


def _meter_values(text: str) -> list[int]:
    """Result meters. Rest (`r1094`) and the pace-column header are not work."""
    scrubbed = _REST_METERS_RE.sub(" ", text)
    found: list[int] = []
    for match in _METER_TOKEN_RE.finditer(scrubbed):
        token = match.group(1)
        start = match.start()
        if start > 0 and scrubbed[start - 1] in ":.":
            continue
        suffix = scrubbed[match.end(): match.end() + 8]
        if token.replace(",", "") in {"500", "1500"} and re.match(r"\s*m\b", suffix, re.IGNORECASE):
            continue
        value = int(token.replace(",", ""))
        if 1900 <= value <= 2099:
            continue
        if 100 <= value <= 100_000:
            found.append(value)
    return found


def _is_data_line(line: str) -> bool:
    return bool(_splits_in(line) or _elapsed_times(line) or _meter_values(line))


def _header_end(lines: list[str]) -> int:
    """Index of the last column-header line before the summary row. -1 if none."""
    seen = False
    last = -1
    for index, line in enumerate(lines):
        if _is_header_line(line):
            seen = True
            last = index
            continue
        if seen and _is_data_line(line):
            break
    return last


def _best_table_meters(meters: list[int]) -> int | None:
    if not meters:
        return None
    larger = [value for value in meters if value not in _PACE_HEADER_METERS]
    return max(larger or meters)


def _parse_title(lines: list[str]) -> dict[str, Any]:
    """Workout name printed above the result table."""
    blob = "\n".join(lines)
    timed = _INTERVAL_TIME_RE.search(blob)
    if timed:
        reps = int(timed.group(1))
        work_each = int(timed.group(2)) * 60 + int(timed.group(3))
        rest_each = None
        if timed.group(4) is not None:
            rest_each = int(timed.group(4)) * 60 + int(timed.group(5))
        return {
            "kind": "intervals_time",
            "reps": reps,
            "work_each": work_each,
            "rest_each": rest_each,
        }
    repeated = _INTERVAL_DISTANCE_RE.search(blob)
    if repeated:
        return {
            "kind": "intervals_distance",
            "reps": int(repeated.group(1)),
            "meters": int(repeated.group(2)),
        }
    distances = [
        int(match.group(1).replace(",", ""))
        for match in _SINGLE_DISTANCE_RE.finditer(blob)
    ]
    if distances:
        return {"kind": "distance", "meters": max(distances)}
    return {"kind": "unknown"}


def _interval_label(reps: int, work_each: int, rest_each: int | None) -> str:
    label = f"{reps}x{_format_clock(work_each)}"
    if rest_each:
        label += f"/{_format_clock(rest_each)}r"
    return label


def _classify_piece(
    title: dict[str, Any],
    distance: int | None,
    duration: int | None,
) -> tuple[str, str]:
    """Return (workout_key, label). Key is blank when the piece is not a chart column."""
    kind = title.get("kind")
    if kind == "intervals_time":
        reps = int(title["reps"])
        work_each = int(title["work_each"])
        rest_each = title.get("rest_each")
        if reps == 1:
            label = _format_clock(work_each)
            if work_each > pacing.STEADY_STATE_MIN_DURATION_SECONDS:
                return "", label
            return label, label
        label = _interval_label(reps, work_each, rest_each)
        if reps == 4 and work_each == 10 * 60:
            return "4x10", label
        if reps == 5 and work_each == 5 * 60:
            return "five_x_5min", label
        return "", label
    if kind == "intervals_distance":
        reps = int(title["reps"])
        meters = int(title["meters"])
        label = f"{reps}x{meters}"
        return _CHART_INTERVAL_DISTANCE.get((reps, meters), ""), label
    if kind == "distance":
        meters = int(title["meters"])
        return _CHART_DISTANCE_KEYS.get(meters, ""), _format_meters(meters)
    if distance in _CHART_DISTANCE_KEYS:
        return _CHART_DISTANCE_KEYS[distance], _format_meters(distance)
    if duration and duration > pacing.STEADY_STATE_MIN_DURATION_SECONDS and distance:
        return "", _format_meters(distance)
    if duration and not (distance and distance in _PACE_HEADER_METERS):
        return "", _format_clock(duration)
    return "", ""


def _looks_like_pm5(text: str) -> bool:
    """Rowing-monitor text. Heart-rate and run screens are not pieces."""
    low = text.lower()
    return (
        "view detail" in low
        or "pm5" in low
        or "concept" in low
        or "/500" in low
        or re.search(r"\b500\s*m\b", low) is not None
    )


def _clock_from_match(match: re.Match) -> float:
    return _clock_seconds(match.group(1), match.group(2), match.group(3), match.group(4))


def _summary_clocks(body: str, distance: int | None) -> tuple[float | None, float | None]:
    """Split is the pace after the total meters. The clock before them is the work time.

    A short piece can finish in 3:19.7, which is inside the pace range, so the
    first M:SS.d on the screen is not the average.
    """
    split = None
    elapsed = None
    anchor = None
    if distance is not None:
        token = str(int(distance))
        comma = f"{int(distance):,}"
        anchor = re.search(rf"\b(?:{re.escape(comma)}|{token})\b", body)
    if anchor:
        prior = list(_ELAPSED_RE.finditer(body[: anchor.start()]))
        if prior:
            elapsed = _clock_from_match(prior[-1])
        for match in _SPLIT_RE.finditer(body[anchor.end() :]):
            total = _clock_seconds(None, match.group(1), match.group(2), match.group(3))
            if 80.0 <= total <= 210.0:
                split = total
                break
    if split is None:
        found = _splits_in(body)
        split = found[0] if found else None
    if elapsed is None:
        long_times = _elapsed_times(body)
        elapsed = long_times[0] if long_times else None
    return split, elapsed


def parse_pm5_screen(text: str) -> dict[str, Any]:
    """Read a Concept2 PM5 result screen.

    The summary row is the first result row. Its split is the average, and
    its meters are the work total. The title (`15,000m`, `1x30:00/1:30r`,
    `4x10:00/5:00r`) names the piece. `/500m` is the pace column, not the
    distance, even when OCR turns it into `500m` or `1500m`.
    """
    empty = {
        "split_seconds": None,
        "distance_meters": None,
        "duration_seconds": None,
        "piece_label": "",
        "workout_key": "",
    }
    prepared = _prepare_ocr(text)
    if not _looks_like_pm5(prepared):
        return empty
    lines = [line.strip() for line in prepared.splitlines()]
    header_at = _header_end(lines)
    # The header line itself contains the pace column (`500m` / `1500m`), not the piece name.
    title = _parse_title(lines[:header_at] if header_at >= 0 else lines[:8])
    body = "\n".join(lines[header_at + 1:] if header_at >= 0 else lines)
    meters = _meter_values(body)

    distance: int | None
    if title.get("kind") == "distance":
        distance = int(title["meters"])
        table = _best_table_meters(meters)
        if table and table > distance:
            distance = table
    elif title.get("kind") == "intervals_distance":
        prescribed = int(title["reps"]) * int(title["meters"])
        table = _best_table_meters(meters)
        distance = table if table and table >= int(prescribed * 0.8) else prescribed
    else:
        distance = _best_table_meters(meters)

    split, elapsed = _summary_clocks(body, distance)
    if title.get("kind") == "intervals_time":
        duration = int(title["reps"]) * int(title["work_each"])
    elif elapsed:
        duration = _round_seconds(elapsed)
    elif distance and split:
        duration = int(round((distance / 500.0) * split))
    else:
        duration = None

    workout_key, label = _classify_piece(title, distance, duration)
    return {
        "split_seconds": split,
        "distance_meters": distance,
        "duration_seconds": duration,
        "piece_label": label,
        "workout_key": workout_key,
    }


def extract_split(text: str) -> float | None:
    """Average /500m from the PM5 summary row, in seconds."""
    return parse_pm5_screen(text)["split_seconds"]


def extract_distance(text: str) -> int | None:
    """Work distance in metres. Ignores the /500m column header."""
    return parse_pm5_screen(text)["distance_meters"]


def _discard_read_image(image_path: str) -> bool:
    """Delete a screenshot after its text has been stored. Never deletes directories."""
    path = Path(image_path)
    try:
        if not path.is_file():
            return False
        path.unlink()
        return True
    except OSError:
        return False


def _clear_image_path(cur, conn, scan_id: int) -> None:
    try:
        cur.execute(
            "UPDATE pending_whatsapp_scans SET image_path = NULL WHERE id = %s",
            (scan_id,),
        )
        conn.commit()
    except mysql.connector.Error as err:
        if getattr(err, "errno", None) != 1048:
            raise
        conn.rollback()
        cur.execute(
            "UPDATE pending_whatsapp_scans SET image_path = '' WHERE id = %s",
            (scan_id,),
        )
        conn.commit()


def run_ocr(image_path: str) -> str:
    """
    Run AWS Textract DetectDocumentText on an image and return all detected
    lines joined into a single string.

    Textract handles natural-scene photos (e.g. a phone photo of a Concept2
    PM5 display) well via its LINE blocks, which are returned in reading order.
    """
    client = _get_textract_client()

    with open(image_path, "rb") as f:
        content = f.read()

    response = client.detect_document_text(Document={"Bytes": content})

    lines = [
        block["Text"]
        for block in response.get("Blocks", [])
        if block.get("BlockType") == "LINE"
    ]
    return "\n".join(lines)


def _normalize_phone(phone: str) -> str:
    """Strip all non-digit characters."""
    return re.sub(r"\D", "", phone or "")


def normalize_phone(phone: str | None) -> str:
    return _normalize_phone(phone or "")


def phones_match(left: str | None, right: str | None) -> bool:
    """True when two numbers are the same, ignoring a leading country code."""
    a = _normalize_phone(left or "")
    b = _normalize_phone(right or "")
    if not a or not b:
        return False
    if a == b:
        return True
    return len(a) >= 10 and len(b) >= 10 and a[-10:] == b[-10:]


def _status_after_link(status: str, split_seconds, workout_id) -> str:
    """A linked scan with a split is matched. Logged and split-less scans keep their status."""
    if split_seconds is not None and not workout_id and status in ("no_user", "pending"):
        return "matched"
    return status


def link_unmatched_scans(phone: str | None = None) -> int:
    """Attach scans that still have no account to a user who now has that number.

    Pass a phone to limit the pass to one number (profile save or registration).
    With no phone, every unmatched scan is checked. Returns how many scans were linked.
    """
    target = _normalize_phone(phone or "")
    if phone is not None and len(target) < 10:
        return 0

    conn = get_db_connection()
    if conn is None:
        return 0

    phone_clause = ""
    params: list[Any] = []
    if target:
        phone_clause = """
          AND CHAR_LENGTH(REGEXP_REPLACE(s.sender_phone, '[^0-9]', '')) >= 10
          AND RIGHT(REGEXP_REPLACE(s.sender_phone, '[^0-9]', ''), 10) = RIGHT(%s, 10)
        """
        params.append(target)

    cur = None
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            f"""
            SELECT s.id, MIN(u.username) AS username,
                   s.status, s.detected_split_seconds, s.workout_id
            FROM pending_whatsapp_scans s
            JOIN rowing_users u
              ON u.whatsapp_phone IS NOT NULL
             AND CHAR_LENGTH(REGEXP_REPLACE(u.whatsapp_phone, '[^0-9]', '')) >= 10
             AND CHAR_LENGTH(REGEXP_REPLACE(s.sender_phone, '[^0-9]', '')) >= 10
             AND RIGHT(REGEXP_REPLACE(u.whatsapp_phone, '[^0-9]', ''), 10)
                 = RIGHT(REGEXP_REPLACE(s.sender_phone, '[^0-9]', ''), 10)
            WHERE (s.matched_username IS NULL OR s.matched_username = '')
              AND s.status NOT IN ('rejected', 'processing')
              {phone_clause}
            GROUP BY s.id, s.status, s.detected_split_seconds, s.workout_id
            """,
            tuple(params),
        )
        rows = cur.fetchall()
        linked = 0
        for row in rows:
            status = _status_after_link(
                row["status"], row["detected_split_seconds"], row["workout_id"]
            )
            cur.execute(
                """
                UPDATE pending_whatsapp_scans
                SET matched_username = %s, status = %s
                WHERE id = %s
                  AND (matched_username IS NULL OR matched_username = '')
                """,
                (row["username"], status, row["id"]),
            )
            linked += cur.rowcount or 0
        conn.commit()
        usernames = sorted({row["username"] for row in rows if row.get("username")})
        cur.close()
        cur = None
        try:
            log_matched_scans()
        except mysql.connector.Error as err:
            print(f"Scan log after link error: {err}")
        for username in usernames:
            try:
                recompute_streak(conn, username)
            except mysql.connector.Error as err:
                print(f"Streak update error: {err}")
        return linked
    finally:
        try:
            if cur is not None:
                cur.close()
        except Exception:  # noqa: BLE001
            pass
        conn.close()


def scan_belongs_to_user(
    scan: dict[str, Any],
    username: str,
    whatsapp_phone: str | None,
    workout_username: str | None = None,
) -> bool:
    """True when a WhatsApp scan is associated with the logged-in athlete."""
    if scan.get("matched_username") == username:
        return True
    if workout_username == username:
        return True
    return phones_match(whatsapp_phone, scan.get("sender_phone"))


def _prepare_workout_values(
    chart: dict[str, Any],
    goal_target_seconds: float,
    split_seconds: float,
    workout_key: str,
    duration_seconds: int | None,
    distance_meters: int | None,
) -> dict[str, Any]:
    effective_dur = pacing.effective_workout_duration(
        duration_seconds, distance_meters, split_seconds
    )
    stored_duration = duration_seconds
    if stored_duration is None and effective_dur is not None:
        stored_duration = effective_dur

    is_steady = pacing.is_steady_state_workout(effective_dur)
    expected = None
    if not is_steady:
        expected = pacing.expected_split_for_workout(
            chart, float(goal_target_seconds), workout_key
        )

    rating, expected, delta = pacing.workout_scoring_fields(
        split_seconds, expected, stored_duration, distance_meters
    )
    return {
        "duration_seconds": stored_duration,
        "effective_duration": effective_dur,
        "is_steady": is_steady,
        "pace_rating": rating,
        "expected_split_seconds": expected,
        "split_delta_seconds": delta,
    }


def save_scan_workout(
    scan_id: int,
    username: str,
    split_seconds: float,
    workout_key: str,
    goal_id: int,
    workout_date: str,
    distance_meters: int | None = None,
    duration_seconds: int | None = None,
    label: str | None = None,
    *,
    update_detected: bool = True,
) -> dict[str, Any]:
    """
    Create or update the erg_workouts record linked to a WhatsApp scan.
    Returns {workout_id, rating, expected, steady, duration_seconds, created} or {error}.
    """
    chart = pacing.load_chart()
    conn = get_db_connection()
    if conn is None:
        return {"error": "Database unavailable"}

    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM pending_whatsapp_scans WHERE id = %s", (scan_id,))
        scan = cur.fetchone()
        if not scan:
            return {"error": "Scan not found"}

        cur.execute(
            "SELECT id, target_seconds FROM erg_goals WHERE id = %s AND username = %s",
            (goal_id, username),
        )
        goal = cur.fetchone()
        if not goal:
            return {"error": "Goal not found for this user"}

        values = _prepare_workout_values(
            chart,
            float(goal["target_seconds"]),
            split_seconds,
            workout_key,
            duration_seconds,
            distance_meters,
        )
        on_chart = workout_key in (chart.get("workout_types") or {})
        if on_chart and not values["is_steady"] and values["expected_split_seconds"] is None:
            return {"error": "Cannot compute expected split from pacing chart"}

        workout_label = label or "WhatsApp import"
        note_suffix = f"WhatsApp scan #{scan_id}"
        existing_id = scan.get("workout_id")
        created = False
        lock_name = None
        if not existing_id:
            lock_name = _lock_workout_day(cur, username, workout_date)
            existing_id = find_same_day_workout(
                cur, username, workout_date, distance_meters, split_seconds
            )

        if existing_id and scan.get("workout_id"):
            cur.execute(
                "SELECT id FROM erg_workouts WHERE id = %s AND username = %s",
                (existing_id, username),
            )
            if not cur.fetchone():
                return {"error": "Linked workout not found for your account"}

            cur.execute(
                """
                UPDATE erg_workouts
                SET goal_id=%s, workout_date=%s, label=%s, duration_seconds=%s,
                    distance_meters=%s, avg_split_seconds=%s, workout_key=%s,
                    pace_rating=%s, expected_split_seconds=%s, split_delta_seconds=%s,
                    notes=%s
                WHERE id=%s AND username=%s
                """,
                (
                    goal_id,
                    workout_date,
                    workout_label,
                    values["duration_seconds"],
                    distance_meters,
                    split_seconds,
                    workout_key,
                    values["pace_rating"],
                    values["expected_split_seconds"],
                    values["split_delta_seconds"],
                    note_suffix,
                    existing_id,
                    username,
                ),
            )
            workout_id = int(existing_id)
        elif existing_id:
            workout_id = int(existing_id)
        else:
            cur.execute(
                """
                INSERT INTO erg_workouts (
                    username, goal_id, workout_date, label,
                    duration_seconds, distance_meters, avg_split_seconds, workout_key,
                    pace_rating, expected_split_seconds, split_delta_seconds, notes
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    username,
                    goal_id,
                    workout_date,
                    workout_label,
                    values["duration_seconds"],
                    distance_meters,
                    split_seconds,
                    workout_key,
                    values["pace_rating"],
                    values["expected_split_seconds"],
                    values["split_delta_seconds"],
                    note_suffix,
                ),
            )
            workout_id = int(cur.lastrowid)
            created = True

        scan_updates = (
            "status='matched', workout_id=%s, matched_username=%s, processed_at=NOW()"
        )
        scan_params: list[Any] = [workout_id, username]
        if update_detected:
            scan_updates += ", detected_split_seconds=%s, detected_distance_meters=%s"
            scan_params.extend([split_seconds, distance_meters])
        scan_params.append(scan_id)
        cur.execute(
            f"UPDATE pending_whatsapp_scans SET {scan_updates} WHERE id = %s",
            tuple(scan_params),
        )
        conn.commit()
        _unlock_workout_day(cur, lock_name)
        return {
            "workout_id": workout_id,
            "rating": values["pace_rating"],
            "expected": values["expected_split_seconds"],
            "steady": values["is_steady"],
            "duration_seconds": values["effective_duration"],
            "created": created,
        }

    except mysql.connector.Error as err:
        conn.rollback()
        return {"error": str(err)}

    finally:
        try:
            cur.close()
        except Exception:  # noqa: BLE001
            pass
        conn.close()


# ---------------------------------------------------------------------------
# Public API — called from Flask routes
# ---------------------------------------------------------------------------

def process_scan(scan_id: int) -> dict[str, Any]:
    """
    Run OCR on one pending scan.  Updates the DB row and returns a result
    dict with keys: ocr_text, split_seconds, distance_meters,
    matched_username, status.  On error returns {error: str}.
    """
    conn = get_db_connection()
    if conn is None:
        return {"error": "Database unavailable"}

    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM pending_whatsapp_scans WHERE id = %s", (scan_id,))
        scan = cur.fetchone()
        if not scan:
            return {"error": "Scan not found"}

        image_path = scan.get("image_path") or ""
        already_read = bool((scan.get("ocr_raw_text") or "").strip())
        if not image_path or not Path(image_path).is_file():
            if already_read:
                logged = log_matched_scans(scan_id)
                workout_id = logged["workout_ids"].get(scan_id)
                if workout_id or scan.get("workout_id"):
                    return {
                        "ocr_text": scan.get("ocr_raw_text"),
                        "split_seconds": scan.get("detected_split_seconds"),
                        "distance_meters": scan.get("detected_distance_meters"),
                        "matched_username": scan.get("matched_username"),
                        "status": scan.get("status"),
                        "workout_id": workout_id or scan.get("workout_id"),
                    }
                if logged["errors"]:
                    return {"error": logged["errors"][0]}
                return {"error": "Image was removed after it was read, and the scan has no split to log"}
            cur.execute(
                "UPDATE pending_whatsapp_scans "
                "SET status='rejected', admin_notes='Image file missing', processed_at=NOW() "
                "WHERE id = %s",
                (scan_id,),
            )
            conn.commit()
            return {"error": "Image file not found on disk"}

        cur.execute(
            "UPDATE pending_whatsapp_scans SET status='processing' WHERE id = %s",
            (scan_id,),
        )
        conn.commit()

        try:
            ocr_text = run_ocr(image_path)
        except Exception as exc:  # noqa: BLE001
            cur.execute(
                "UPDATE pending_whatsapp_scans "
                "SET status='pending', admin_notes=%s WHERE id = %s",
                (f"OCR error: {exc}", scan_id),
            )
            conn.commit()
            return {"error": f"OCR failed: {exc}"}

        reading = parse_pm5_screen(ocr_text)
        split_seconds = reading["split_seconds"]
        distance_meters = reading["distance_meters"]
        ensure_scan_reading_columns(cur, conn)

        sender_norm = _normalize_phone(scan["sender_phone"])
        cur.execute(
            "SELECT username FROM rowing_users "
            "WHERE REGEXP_REPLACE(whatsapp_phone, '[^0-9]', '') = %s "
            "   OR ("
            "        CHAR_LENGTH(%s) >= 10 "
            "        AND CHAR_LENGTH(REGEXP_REPLACE(whatsapp_phone, '[^0-9]', '')) >= 10 "
            "        AND RIGHT(REGEXP_REPLACE(whatsapp_phone, '[^0-9]', ''), 10) = RIGHT(%s, 10)"
            "   ) "
            "LIMIT 1",
            (sender_norm, sender_norm, sender_norm),
        )
        user_row = cur.fetchone()
        matched_username = user_row["username"] if user_row else None

        new_status = "matched" if (matched_username and split_seconds) else "no_user"

        cur.execute(
            """
            UPDATE pending_whatsapp_scans
            SET ocr_raw_text        = %s,
                detected_split_seconds   = %s,
                detected_distance_meters = %s,
                detected_duration_seconds = %s,
                detected_piece_label = %s,
                detected_workout_key = %s,
                matched_username         = %s,
                status                   = %s,
                admin_notes              = CASE
                    WHEN admin_notes LIKE 'OCR error:%' THEN NULL
                    ELSE admin_notes
                END,
                processed_at             = NOW()
            WHERE id = %s
            """,
            (
                ocr_text,
                split_seconds,
                distance_meters,
                reading["duration_seconds"],
                _blank_to_none(reading["piece_label"]),
                _blank_to_none(reading["workout_key"]),
                matched_username,
                new_status,
                scan_id,
            ),
        )
        conn.commit()

        if ocr_text.strip() and _discard_read_image(image_path):
            _clear_image_path(cur, conn, scan_id)

        logged = log_matched_scans(scan_id)
        return {
            "ocr_text": ocr_text,
            "split_seconds": split_seconds,
            "distance_meters": distance_meters,
            "duration_seconds": reading["duration_seconds"],
            "piece_label": reading["piece_label"],
            "workout_key": reading["workout_key"],
            "matched_username": matched_username,
            "status": new_status,
            "workout_id": logged["workout_ids"].get(scan_id),
        }

    finally:
        try:
            cur.close()
        except Exception:  # noqa: BLE001
            pass
        conn.close()


_LA = ZoneInfo("America/Los_Angeles")


def _session_date(value) -> date | None:
    """Workout date in Pacific time. Stored WhatsApp timestamps are UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(_LA).date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace(" ", "T"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(_LA).date()


_IMPORT_COLUMNS_READY = False
_ALWAYS_PROVIDED = {
    "username",
    "workout_date",
    "label",
    "avg_split_seconds",
    "notes",
    "machine",
    "entry_status",
    "created_at",
}


def _allow_empty_score_columns(cur, conn) -> None:
    """Let an imported photo omit goal and pace fields the table marks required."""
    global _IMPORT_COLUMNS_READY
    if _IMPORT_COLUMNS_READY:
        return
    cur.execute(
        """
        SELECT COLUMN_NAME, COLUMN_TYPE
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'erg_workouts'
          AND IS_NULLABLE = 'NO'
          AND EXTRA NOT LIKE '%auto_increment%'
          AND COLUMN_NAME IN (
              'pace_rating', 'expected_split_seconds', 'split_delta_seconds',
              'goal_id', 'duration_seconds', 'distance_meters'
          )
        """
    )
    for row in cur.fetchall():
        name = str(row["COLUMN_NAME"])
        column_type = str(row["COLUMN_TYPE"])
        if name in _ALWAYS_PROVIDED or not re.fullmatch(r"[A-Za-z0-9_]+", name):
            continue
        if not re.fullmatch(r"[A-Za-z0-9(),' ]+", column_type):
            continue
        cur.execute(f"ALTER TABLE erg_workouts MODIFY COLUMN `{name}` {column_type} NULL")
    conn.commit()
    _IMPORT_COLUMNS_READY = True


def _split_key(split_seconds: Any) -> float | None:
    if split_seconds is None or split_seconds == "":
        return None
    try:
        return round(float(split_seconds), 1)
    except (TypeError, ValueError):
        return None


def find_same_day_workout(cur, username: str, session_day, distance_meters, split_seconds) -> int | None:
    """Return an existing workout with the same rower, day, meters, and split."""
    split_key = _split_key(split_seconds)
    if not username or session_day is None or distance_meters is None or split_key is None:
        return None
    cur.execute(
        """
        SELECT id FROM erg_workouts
        WHERE username = %s
          AND workout_date = %s
          AND distance_meters = %s
          AND avg_split_seconds IS NOT NULL
          AND ROUND(avg_split_seconds, 1) = %s
          AND (entry_status IS NULL OR entry_status <> 'rejected')
        ORDER BY id
        LIMIT 1
        """,
        (username, session_day, int(distance_meters), split_key),
    )
    found = cur.fetchone()
    if not found:
        return None
    return int(found["id"] if isinstance(found, dict) else found[0])


def _lock_workout_day(cur, username: str, session_day) -> str:
    name = f"usdrowing-workout:{username}:{session_day}"[:64]
    cur.execute("SELECT GET_LOCK(%s, 15)", (name,))
    row = cur.fetchone()
    locked = row[0] if not isinstance(row, dict) else next(iter(row.values()))
    if int(locked or 0) != 1:
        raise RuntimeError(f"Could not lock workouts for {username} on {session_day}")
    return name


def _unlock_workout_day(cur, name: str | None) -> None:
    if not name:
        return
    try:
        cur.execute("SELECT RELEASE_LOCK(%s)", (name,))
        cur.fetchone()
    except mysql.connector.Error:
        pass


def prune_duplicate_workouts(dry_run: bool = False) -> dict[str, Any]:
    """Delete extra workouts that repeat the same rower, day, meters, and split.

    The oldest row is kept. Scans that pointed at a removed row are moved to
    the kept workout. Rejected rows are left alone.
    """
    conn = get_db_connection()
    if conn is None:
        return {"error": "Database unavailable", "groups": [], "removed": 0}
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(
            """
            SELECT username, workout_date, distance_meters,
                   ROUND(avg_split_seconds, 1) AS split_key,
                   GROUP_CONCAT(id ORDER BY id) AS ids
            FROM erg_workouts
            WHERE distance_meters IS NOT NULL
              AND avg_split_seconds IS NOT NULL
              AND (entry_status IS NULL OR entry_status <> 'rejected')
            GROUP BY username, workout_date, distance_meters, ROUND(avg_split_seconds, 1)
            HAVING COUNT(*) > 1
            ORDER BY workout_date, username
            """
        )
        groups = []
        removed = 0
        affected: set[str] = set()
        for row in cur.fetchall():
            ids = [int(part) for part in str(row["ids"]).split(",") if part]
            if len(ids) < 2:
                continue
            keep_id, extra_ids = ids[0], ids[1:]
            groups.append({
                "username": row["username"],
                "workout_date": str(row["workout_date"]),
                "distance_meters": row["distance_meters"],
                "split_seconds": float(row["split_key"]),
                "keep_id": keep_id,
                "remove_ids": extra_ids,
            })
            if dry_run:
                removed += len(extra_ids)
                continue
            for extra_id in extra_ids:
                cur.execute(
                    "UPDATE pending_whatsapp_scans SET workout_id = %s WHERE workout_id = %s",
                    (keep_id, extra_id),
                )
                cur.execute("DELETE FROM erg_workouts WHERE id = %s", (extra_id,))
                removed += 1
            affected.add(row["username"])
        if not dry_run:
            conn.commit()
            for username in sorted(affected):
                recompute_streak(conn, username)
        return {"groups": groups, "removed": removed, "error": None}
    except mysql.connector.Error as err:
        conn.rollback()
        return {"groups": [], "removed": 0, "error": str(err)}
    finally:
        cur.close()
        conn.close()


def _insert_imported_workout(cur, conn, values: tuple) -> int:
    """Insert a leaderboard row. Pace and goal stay empty when the photo has neither."""
    _allow_empty_score_columns(cur, conn)
    cur.execute(
        """
        INSERT INTO erg_workouts (
            username, workout_date, label, duration_seconds, distance_meters,
            avg_split_seconds, pace_rating, expected_split_seconds, split_delta_seconds,
            goal_id, workout_key, notes, machine, entry_status, created_at
        ) VALUES (%s, %s, %s, %s, %s, %s, NULL, NULL, NULL, NULL, %s, %s, 'rower', 'accepted', %s)
        """,
        values,
    )
    return int(cur.lastrowid)


def _blank_to_none(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def _reading_for_scan(row: dict[str, Any]) -> dict[str, Any]:
    """Prefer a fresh read of the stored OCR over the old detected columns."""
    text = (row.get("ocr_raw_text") or "").strip()
    if text:
        return parse_pm5_screen(text)
    distance = row.get("detected_distance_meters")
    split = row.get("detected_split_seconds")
    duration = row.get("detected_duration_seconds")
    return {
        "split_seconds": float(split) if split is not None else None,
        "distance_meters": int(distance) if distance is not None else None,
        "duration_seconds": int(duration) if duration is not None else None,
        "piece_label": row.get("detected_piece_label") or "",
        "workout_key": row.get("detected_workout_key") or "",
    }


_SCAN_READING_READY = False
_STREAK_READY = False


def ensure_scan_reading_columns(cur, conn) -> None:
    """Store the piece name, work time, and chart key beside the old split and meters."""
    global _SCAN_READING_READY
    if _SCAN_READING_READY:
        return
    alters = (
        "ALTER TABLE pending_whatsapp_scans ADD COLUMN detected_duration_seconds INT NULL",
        "ALTER TABLE pending_whatsapp_scans ADD COLUMN detected_piece_label VARCHAR(80) NULL",
        "ALTER TABLE pending_whatsapp_scans ADD COLUMN detected_workout_key VARCHAR(64) NULL",
    )
    for stmt in alters:
        try:
            cur.execute(stmt)
            conn.commit()
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1060:
                raise
            conn.rollback()
    _SCAN_READING_READY = True


def _ensure_streak_columns(cur, conn) -> None:
    global _STREAK_READY
    if _STREAK_READY:
        return
    alters = (
        "ALTER TABLE rowing_users ADD COLUMN streak_count INT NOT NULL DEFAULT 0",
        "ALTER TABLE rowing_users ADD COLUMN streak_last_workout_date DATE NULL",
    )
    for stmt in alters:
        try:
            cur.execute(stmt)
            conn.commit()
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1060:
                raise
            conn.rollback()
    _STREAK_READY = True


def recompute_streak(conn, username: str) -> int:
    """Set the streak from every logged day, not only the latest import."""
    cur = conn.cursor(dictionary=True)
    try:
        _ensure_streak_columns(cur, conn)
        cur.execute(
            """
            SELECT workout_date FROM erg_workouts
            WHERE username = %s
              AND (entry_status IS NULL OR entry_status <> 'rejected')
            """,
            (username,),
        )
        days = []
        for row in cur.fetchall():
            value = row.get("workout_date")
            if isinstance(value, datetime):
                days.append(value.date())
            elif isinstance(value, date):
                days.append(value)
        count, last = pacing.streak_from_dates(days)
        cur.execute(
            """
            UPDATE rowing_users
            SET streak_count = %s, streak_last_workout_date = %s
            WHERE username = %s
            """,
            (count, last, username),
        )
        conn.commit()
        return int(count)
    finally:
        cur.close()


def log_matched_scans(scan_id: int | None = None) -> dict[str, Any]:
    """Create erg_workouts rows for matched scans that were never logged.

    The leaderboard reads erg_workouts. A matched scan stays invisible until
    this runs. The workout date is the day the photo was sent. Distance, split,
    and piece type come from the PM5 summary row, not the pace-column header.
    """
    conn = get_db_connection()
    if conn is None:
        return {"logged": 0, "errors": ["Database unavailable"], "workout_ids": {}}

    where_id = "AND s.id = %s" if scan_id is not None else ""
    params: tuple = (scan_id,) if scan_id is not None else ()
    logged = 0
    errors: list[str] = []
    workout_ids: dict[int, int] = {}
    usernames: set[str] = set()
    cur = None
    try:
        cur = conn.cursor(dictionary=True)
        ensure_scan_reading_columns(cur, conn)
        cur.execute(
            f"""
            SELECT s.id, s.matched_username, s.received_at, s.ocr_raw_text,
                   s.detected_split_seconds, s.detected_distance_meters,
                   s.detected_duration_seconds, s.detected_piece_label,
                   s.detected_workout_key
            FROM pending_whatsapp_scans s
            WHERE s.workout_id IS NULL
              AND s.matched_username IS NOT NULL
              AND s.matched_username != ''
              AND s.status != 'rejected'
              {where_id}
            ORDER BY s.id
            """,
            params,
        )
        rows = cur.fetchall()
        for row in rows:
            scan_key = int(row["id"])
            username = row["matched_username"]
            session_day = _session_date(row.get("received_at"))
            if session_day is None:
                errors.append(f"scan #{scan_key}: no message date to log")
                continue
            reading = _reading_for_scan(row)
            split_seconds = reading["split_seconds"]
            if split_seconds is None and row.get("detected_split_seconds") is not None:
                split_seconds = float(row["detected_split_seconds"])
            if split_seconds is None:
                continue
            distance_value = reading["distance_meters"]
            if distance_value is None and row.get("detected_distance_meters") is not None:
                distance_value = int(row["detected_distance_meters"])
            duration_seconds = reading["duration_seconds"]
            if duration_seconds is None:
                duration_seconds = pacing.effective_workout_duration(
                    None, distance_value, split_seconds
                )
            piece_label = reading["piece_label"] or "WhatsApp import"
            workout_key = reading["workout_key"] or ""
            lock_name = _lock_workout_day(cur, username, session_day)
            try:
                existing_id = find_same_day_workout(
                    cur, username, session_day, distance_value, split_seconds
                )
            except Exception:
                _unlock_workout_day(cur, lock_name)
                raise
            if existing_id is None:
                try:
                    existing_id = _insert_imported_workout(
                        cur,
                        conn,
                        (
                            username,
                            session_day,
                            piece_label,
                            duration_seconds,
                            distance_value,
                            split_seconds,
                            workout_key,
                            f"WhatsApp scan #{scan_key}",
                            session_day,
                        ),
                    )
                except mysql.connector.Error as err:
                    conn.rollback()
                    _unlock_workout_day(cur, lock_name)
                    errors.append(f"scan #{scan_key}: {err}")
                    continue
            cur.execute(
                """
                UPDATE pending_whatsapp_scans
                SET workout_id = %s, status = 'matched', matched_username = %s,
                    detected_split_seconds = %s, detected_distance_meters = %s,
                    detected_duration_seconds = %s, detected_piece_label = %s,
                    detected_workout_key = %s
                WHERE id = %s AND workout_id IS NULL
                """,
                (
                    existing_id,
                    username,
                    split_seconds,
                    distance_value,
                    duration_seconds,
                    _blank_to_none(reading["piece_label"]),
                    _blank_to_none(reading["workout_key"]),
                    scan_key,
                ),
            )
            conn.commit()
            _unlock_workout_day(cur, lock_name)
            workout_ids[scan_key] = existing_id
            usernames.add(username)
            logged += 1
        cur.close()
        cur = None
        for username in usernames:
            try:
                recompute_streak(conn, username)
            except mysql.connector.Error as err:
                errors.append(f"streak {username}: {err}")
        return {"logged": logged, "errors": errors, "workout_ids": workout_ids}
    finally:
        try:
            if cur is not None:
                cur.close()
        except Exception:  # noqa: BLE001
            pass
        conn.close()


def _values_differ(old: Any, new: Any, tolerance: float = 0.05) -> bool:
    if new is None:
        return False
    if old is None:
        return True
    try:
        return abs(float(old) - float(new)) > tolerance
    except (TypeError, ValueError):
        return str(old) != str(new)


def _score_fields(
    chart: dict[str, Any],
    workout_key: str,
    split_seconds: float | None,
    duration_seconds: int | None,
    distance_meters: int | None,
    goal_seconds: float | None,
) -> tuple[int | None, float | None, float | None]:
    steady = pacing.is_steady_state_workout(
        pacing.effective_workout_duration(duration_seconds, distance_meters, split_seconds)
    )
    on_chart = workout_key in (chart.get("workout_types") or {})
    if steady or not on_chart or split_seconds is None or goal_seconds is None:
        return None, None, None
    expected = pacing.expected_split_for_workout(chart, float(goal_seconds), workout_key)
    return pacing.workout_scoring_fields(split_seconds, expected, duration_seconds, distance_meters)


def repair_stored_readings(*, dry_run: bool = False) -> dict[str, Any]:
    """Re-read stored PM5 text and correct the scan plus its logged workout.

    Also rebuilds every streak from logged dates. WhatsApp imports used to
    leave the counter at 0.
    """
    conn = get_db_connection()
    if conn is None:
        return {"error": "Database unavailable", "scans": [], "streaks": [], "logged": 0}

    chart = pacing.load_chart()
    changes: list[dict[str, Any]] = []
    cur = None
    try:
        cur = conn.cursor(dictionary=True)
        ensure_scan_reading_columns(cur, conn)
        cur.execute(
            """
            SELECT id, ocr_raw_text, detected_split_seconds, detected_distance_meters,
                   detected_duration_seconds, detected_piece_label, detected_workout_key,
                   workout_id
            FROM pending_whatsapp_scans
            WHERE ocr_raw_text IS NOT NULL AND ocr_raw_text != ''
            ORDER BY id
            """
        )
        scans = cur.fetchall()
        for scan in scans:
            reading = parse_pm5_screen(scan["ocr_raw_text"] or "")
            scan_changed = (
                _values_differ(scan.get("detected_split_seconds"), reading["split_seconds"])
                or (
                    reading["distance_meters"] is not None
                    and int(scan.get("detected_distance_meters") or -1) != int(reading["distance_meters"])
                )
                or (
                    reading["duration_seconds"] is not None
                    and int(scan.get("detected_duration_seconds") or -1) != int(reading["duration_seconds"])
                )
                or (reading["piece_label"] or "") != (scan.get("detected_piece_label") or "")
                or (reading["workout_key"] or "") != (scan.get("detected_workout_key") or "")
            )
            workout_note = None
            if scan.get("workout_id") and reading["split_seconds"] is not None:
                workout_note = _repair_linked_workout(
                    cur, conn, chart, int(scan["workout_id"]), reading, dry_run
                )
            if scan_changed and reading["split_seconds"] is not None and not dry_run:
                cur.execute(
                    """
                    UPDATE pending_whatsapp_scans
                    SET detected_split_seconds = %s,
                        detected_distance_meters = %s,
                        detected_duration_seconds = %s,
                        detected_piece_label = %s,
                        detected_workout_key = %s
                    WHERE id = %s
                    """,
                    (
                        reading["split_seconds"],
                        reading["distance_meters"],
                        reading["duration_seconds"],
                        _blank_to_none(reading["piece_label"]),
                        _blank_to_none(reading["workout_key"]),
                        scan["id"],
                    ),
                )
                conn.commit()
            if (scan_changed and reading["split_seconds"] is not None) or workout_note:
                changes.append(
                    {
                        "scan_id": int(scan["id"]),
                        "distance_meters": reading["distance_meters"],
                        "split_seconds": reading["split_seconds"],
                        "duration_seconds": reading["duration_seconds"],
                        "piece_label": reading["piece_label"],
                        "workout_key": reading["workout_key"],
                        "workout": workout_note,
                    }
                )
        logged = {"logged": 0, "errors": []}
        if not dry_run:
            cur.close()
            cur = None
            logged = log_matched_scans()
            cur = conn.cursor(dictionary=True)
        streaks = _rebuild_streaks(cur, conn, dry_run)
        return {
            "error": None,
            "scans": changes,
            "streaks": streaks,
            "logged": logged.get("logged", 0) if isinstance(logged, dict) else 0,
            "log_errors": logged.get("errors", []) if isinstance(logged, dict) else [],
        }
    finally:
        try:
            if cur is not None:
                cur.close()
        except Exception:  # noqa: BLE001
            pass
        conn.close()


def _repair_linked_workout(cur, conn, chart, workout_id: int, reading: dict[str, Any], dry_run: bool) -> str | None:
    cur.execute(
        """
        SELECT w.id, w.distance_meters, w.avg_split_seconds, w.duration_seconds,
               w.workout_key, w.label, w.goal_id, g.target_seconds
        FROM erg_workouts w
        LEFT JOIN erg_goals g ON g.id = w.goal_id
        WHERE w.id = %s
        """,
        (workout_id,),
    )
    found = cur.fetchall()
    workout = found[0] if found else None
    if not workout:
        return None
    _allow_empty_score_columns(cur, conn)
    distance_changed = _values_differ(workout.get("distance_meters"), reading["distance_meters"], 0.5)
    split_changed = _values_differ(workout.get("avg_split_seconds"), reading["split_seconds"])
    duration_changed = _values_differ(workout.get("duration_seconds"), reading["duration_seconds"], 0.5)
    current_key = workout.get("workout_key") or ""
    new_key = reading["workout_key"] or ""
    replace_key = new_key != current_key and (
        current_key in ("", "ten_x_500") or distance_changed or split_changed
    )
    current_label = (workout.get("label") or "").strip()
    new_label = reading["piece_label"] or ""
    replace_label = bool(new_label) and current_label in ("", "WhatsApp import")
    if not any((distance_changed, split_changed, duration_changed, replace_key, replace_label)):
        return None
    stored_key = new_key if replace_key else current_key
    stored_label = new_label if replace_label else current_label
    stored_distance = reading["distance_meters"] if distance_changed else workout.get("distance_meters")
    stored_split = reading["split_seconds"] if split_changed else workout.get("avg_split_seconds")
    stored_duration = reading["duration_seconds"] if duration_changed else workout.get("duration_seconds")
    rating, expected, delta = _score_fields(
        chart,
        stored_key,
        float(stored_split) if stored_split is not None else None,
        int(stored_duration) if stored_duration is not None else None,
        int(stored_distance) if stored_distance is not None else None,
        float(workout["target_seconds"]) if workout.get("target_seconds") is not None else None,
    )
    note = (
        f"workout #{workout_id}: {workout.get('distance_meters')}m "
        f"{workout.get('avg_split_seconds')} {current_key or '—'} -> "
        f"{stored_distance}m {stored_split} {stored_key or stored_label or '—'}"
    )
    if dry_run:
        return note
    cur.execute(
        """
        UPDATE erg_workouts
        SET distance_meters = %s, avg_split_seconds = %s, duration_seconds = %s,
            workout_key = %s, label = %s, pace_rating = %s,
            expected_split_seconds = %s, split_delta_seconds = %s
        WHERE id = %s
        """,
        (
            stored_distance,
            stored_split,
            stored_duration,
            stored_key,
            stored_label or None,
            rating,
            expected,
            delta,
            workout_id,
        ),
    )
    conn.commit()
    return note


def _rebuild_streaks(cur, conn, dry_run: bool) -> list[dict[str, Any]]:
    _ensure_streak_columns(cur, conn)
    cur.execute(
        """
        SELECT username, streak_count
        FROM rowing_users
        WHERE EXISTS (
            SELECT 1 FROM erg_workouts w WHERE w.username = rowing_users.username
        )
        ORDER BY username
        """
    )
    updates: list[dict[str, Any]] = []
    for user in cur.fetchall():
        username = user["username"]
        cur.execute(
            """
            SELECT workout_date FROM erg_workouts
            WHERE username = %s
              AND (entry_status IS NULL OR entry_status <> 'rejected')
            """,
            (username,),
        )
        days = []
        for row in cur.fetchall():
            value = row.get("workout_date")
            if isinstance(value, datetime):
                days.append(value.date())
            elif isinstance(value, date):
                days.append(value)
        count, last = pacing.streak_from_dates(days)
        previous = int(user["streak_count"] or 0)
        if previous == count:
            continue
        updates.append({"username": username, "previous": previous, "streak": count, "last": last})
        if not dry_run:
            cur.execute(
                """
                UPDATE rowing_users
                SET streak_count = %s, streak_last_workout_date = %s
                WHERE username = %s
                """,
                (count, last, username),
            )
    if updates and not dry_run:
        conn.commit()
    return updates


def list_ocr_queue() -> dict[str, Any]:
    """Scans that still need a read: pending or stuck, including an earlier OCR error.

    A previous failure leaves status as pending and stores the reason in admin_notes.
    Those rows are included. Scans that already have OCR text are not.
    """
    conn = get_db_connection()
    if conn is None:
        return {"rows": [], "error": "Database unavailable"}

    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            SELECT id, status, admin_notes, image_path
            FROM pending_whatsapp_scans
            WHERE status IN ('pending', 'processing')
              AND (ocr_raw_text IS NULL OR ocr_raw_text = '')
            ORDER BY received_at, id
            """
        )
        rows = cur.fetchall()
        cur.close()
        return {"rows": rows, "error": None}
    finally:
        conn.close()


def _with_logged_workouts(payload: dict[str, Any]) -> dict[str, Any]:
    """Turn matched scans that already have a split into leaderboard workouts."""
    logged = log_matched_scans()
    payload["logged"] = logged["logged"]
    payload["log_errors"] = logged["errors"]
    return payload


def process_all_pending() -> dict[str, Any]:
    """Link unmatched scans, then OCR every pending or stuck scan that has no text yet.

    Returns processed, errors, linked, waiting, blocked, results, and logged.
    When boto3 is missing, no row is rewritten: the same error is not stored again.
    Matched scans are still logged as workouts.
    """
    linked = 0
    try:
        linked = link_unmatched_scans()
    except mysql.connector.Error as err:
        print(f"Scan link error: {err}")

    queue = list_ocr_queue()
    if queue.get("error"):
        return _with_logged_workouts({
            "processed": 0,
            "errors": 0,
            "linked": linked,
            "waiting": 0,
            "blocked": queue["error"],
            "results": [],
        })

    rows = queue["rows"]
    missing = textract_import_error()
    if missing:
        return _with_logged_workouts({
            "processed": 0,
            "errors": 0,
            "linked": linked,
            "waiting": len(rows),
            "blocked": missing,
            "results": [
                {
                    "id": row["id"],
                    "status": row.get("status"),
                    "note": row.get("admin_notes") or "",
                    "skipped": True,
                }
                for row in rows
            ],
        })

    processed = 0
    errors = 0
    results: list[dict[str, Any]] = []
    for row in rows:
        result = process_scan(int(row["id"]))
        result["id"] = row["id"]
        results.append(result)
        if result.get("error"):
            errors += 1
        else:
            processed += 1

    logged_now = sum(1 for item in results if item.get("workout_id"))
    payload = _with_logged_workouts({
        "processed": processed,
        "errors": errors,
        "linked": linked,
        "waiting": len(rows),
        "blocked": None,
        "results": results,
    })
    payload["logged"] = logged_now + payload["logged"]
    return payload


def approve_scan(
    scan_id: int,
    username: str,
    split_seconds: float,
    workout_key: str,
    goal_id: int,
    workout_date: str,
    distance_meters: int | None = None,
    duration_seconds: int | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Convert an approved scan into an erg_workouts record (admin)."""
    return save_scan_workout(
        scan_id,
        username,
        split_seconds,
        workout_key,
        goal_id,
        workout_date,
        distance_meters=distance_meters,
        duration_seconds=duration_seconds,
        label=label,
    )
