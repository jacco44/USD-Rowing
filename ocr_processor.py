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

import pacing
from database import get_db_connection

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

# Distance as shown on PM5: "4,523 m", "10000m", "2k", etc.
_DIST_COMMA_RE = re.compile(r"\b(\d{1,2}[,]\d{3})\s*m\b", re.IGNORECASE)
_DIST_PLAIN_RE = re.compile(r"\b(\d{3,5})\s*m\b", re.IGNORECASE)
_DIST_K_RE = re.compile(r"\b(\d+(?:\.\d)?)\s*k\b", re.IGNORECASE)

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


def extract_split(text: str) -> float | None:
    """
    Return the first plausible per-500m split in *seconds* found in text,
    or None.

    Strategy: collect all M:SS.d matches, filter to 80–210 s, return the
    one whose value is most central to typical rowing pace (prefer ~120 s).
    """
    text = _clean(text)
    candidates: list[float] = []
    for m in _SPLIT_RE.finditer(text):
        mins, secs, tenths = int(m.group(1)), int(m.group(2)), int(m.group(3))
        total = mins * 60 + secs + tenths / 10.0
        if 80.0 <= total <= 210.0:
            candidates.append(total)

    if not candidates:
        return None
    return min(candidates, key=lambda v: abs(v - 120.0))


def extract_distance(text: str) -> int | None:
    """Return distance in metres if found, else None."""
    text = _clean(text)

    for m in _DIST_COMMA_RE.finditer(text):
        d = int(m.group(1).replace(",", ""))
        if 500 <= d <= 50_000:
            return d

    for m in _DIST_PLAIN_RE.finditer(text):
        d = int(m.group(1))
        if 500 <= d <= 50_000:
            return d

    for m in _DIST_K_RE.finditer(text):
        d = int(float(m.group(1)) * 1000)
        if 500 <= d <= 50_000:
            return d

    return None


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
        if not values["is_steady"] and values["expected_split_seconds"] is None:
            return {"error": "Cannot compute expected split from pacing chart"}

        workout_label = label or "WhatsApp import"
        note_suffix = f"WhatsApp scan #{scan_id}"
        existing_id = scan.get("workout_id")
        created = False

        if existing_id:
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

        split_seconds = extract_split(ocr_text)
        distance_meters = extract_distance(ocr_text)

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
                matched_username         = %s,
                status                   = %s,
                admin_notes              = CASE
                    WHEN admin_notes LIKE 'OCR error:%' THEN NULL
                    ELSE admin_notes
                END,
                processed_at             = NOW()
            WHERE id = %s
            """,
            (ocr_text, split_seconds, distance_meters, matched_username, new_status, scan_id),
        )
        conn.commit()

        if ocr_text.strip() and _discard_read_image(image_path):
            _clear_image_path(cur, conn, scan_id)

        logged = log_matched_scans(scan_id)
        return {
            "ocr_text": ocr_text,
            "split_seconds": split_seconds,
            "distance_meters": distance_meters,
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


def _insert_imported_workout(cur, conn, values: tuple) -> int:
    """Insert a leaderboard row. Pace and goal stay empty when the photo has neither."""
    _allow_empty_score_columns(cur, conn)
    cur.execute(
        """
        INSERT INTO erg_workouts (
            username, workout_date, label, duration_seconds, distance_meters,
            avg_split_seconds, pace_rating, expected_split_seconds, split_delta_seconds,
            goal_id, workout_key, notes, machine, entry_status, created_at
        ) VALUES (%s, %s, %s, %s, %s, %s, NULL, NULL, NULL, NULL, '', %s, 'rower', 'accepted', %s)
        """,
        values,
    )
    return int(cur.lastrowid)


def log_matched_scans(scan_id: int | None = None) -> dict[str, Any]:
    """Create erg_workouts rows for matched scans that were never logged.

    The leaderboard reads erg_workouts. A matched scan stays invisible until
    this runs. The workout date is the day the photo was sent.
    """
    conn = get_db_connection()
    if conn is None:
        return {"logged": 0, "errors": ["Database unavailable"], "workout_ids": {}}

    where_id = "AND s.id = %s" if scan_id is not None else ""
    params: tuple = (scan_id,) if scan_id is not None else ()
    logged = 0
    errors: list[str] = []
    workout_ids: dict[int, int] = {}
    cur = None
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            f"""
            SELECT s.id, s.matched_username, s.received_at,
                   s.detected_split_seconds, s.detected_distance_meters
            FROM pending_whatsapp_scans s
            WHERE s.workout_id IS NULL
              AND s.matched_username IS NOT NULL
              AND s.matched_username != ''
              AND s.detected_split_seconds IS NOT NULL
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
            distance = row.get("detected_distance_meters")
            distance_value = int(distance) if distance is not None else None
            split_seconds = float(row["detected_split_seconds"])
            duration_seconds = pacing.effective_workout_duration(
                None, distance_value, split_seconds
            )
            existing_id = None
            if distance_value is not None:
                cur.execute(
                    """
                    SELECT id FROM erg_workouts
                    WHERE username = %s AND workout_date = %s
                      AND distance_meters = %s
                      AND (entry_status IS NULL OR entry_status != 'rejected')
                    ORDER BY id
                    LIMIT 1
                    """,
                    (username, session_day, distance_value),
                )
                found = cur.fetchone()
                if found:
                    existing_id = int(found["id"])
            if existing_id is None:
                try:
                    existing_id = _insert_imported_workout(
                        cur,
                        conn,
                        (
                            username,
                            session_day,
                            "WhatsApp import",
                            duration_seconds,
                            distance_value,
                            split_seconds,
                            f"WhatsApp scan #{scan_key}",
                            session_day,
                        ),
                    )
                except mysql.connector.Error as err:
                    conn.rollback()
                    errors.append(f"scan #{scan_key}: {err}")
                    continue
            cur.execute(
                """
                UPDATE pending_whatsapp_scans
                SET workout_id = %s, status = 'matched', matched_username = %s
                WHERE id = %s AND workout_id IS NULL
                """,
                (existing_id, username, scan_key),
            )
            conn.commit()
            workout_ids[scan_key] = existing_id
            logged += 1
        return {"logged": logged, "errors": errors, "workout_ids": workout_ids}
    finally:
        try:
            if cur is not None:
                cur.close()
        except Exception:  # noqa: BLE001
            pass
        conn.close()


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
