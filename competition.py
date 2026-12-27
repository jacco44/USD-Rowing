"""Roster, settings, and session loading for the winter-break competition.

Schema changes are additive: new tables, and new columns on rowing_users and
erg_workouts. Existing rows stay. Dropping the new tables and columns rolls
this back. The break window, weights, and workout list live in
data/break_competition.json. Team assignment after the first seed lives on
the roster row so a reassignment is one field.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import mysql.connector

import break_scoring
from break_scoring import Member, Session

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "data" / "break_competition.json"
UPLOAD_DIR = BASE_DIR / "data" / "session_uploads"

_config_cache: dict | None = None
_config_mtime: float | None = None
_schema_ready = False
_roster_seeded = False


def load_config() -> dict:
    global _config_cache, _config_mtime
    mtime = CONFIG_PATH.stat().st_mtime
    if _config_cache is not None and _config_mtime == mtime:
        return _config_cache
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    _config_cache = data
    _config_mtime = mtime
    return data


def save_config(data: dict) -> None:
    global _config_cache, _config_mtime
    CONFIG_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    _config_cache = data
    _config_mtime = CONFIG_PATH.stat().st_mtime


def timezone_name() -> str:
    return load_config().get("timezone") or "America/Los_Angeles"


def zone():
    return ZoneInfo(timezone_name())


def today_local(now: datetime | None = None) -> date:
    current = now or datetime.now(zone())
    if current.tzinfo is None:
        current = current.replace(tzinfo=zone())
    return current.astimezone(zone()).date()


def wall_now() -> datetime:
    """Naive local wall time so MySQL DATETIME matches America/Los_Angeles."""
    return datetime.now(zone()).replace(tzinfo=None)


def parse_config_date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value)[:10])


def window_bounds(config: dict | None = None) -> tuple[date | None, date | None, date | None]:
    config = config or load_config()
    window = config.get("window") or {}
    return (
        parse_config_date(window.get("start")),
        parse_config_date(window.get("end")),
        parse_config_date(window.get("log_deadline")),
    )


def recommended_keys(config: dict | None = None) -> list[str]:
    """No separate coach workout list. Progress uses the workout type already on the log."""
    return []


def workout_name(key: str | None, config: dict | None = None) -> str:
    if not key:
        return "Other"
    config = config or load_config()
    for row in config.get("workouts") or []:
        if row.get("key") == key:
            return row.get("name") or key
    try:
        from scripts import pacing

        meta = (pacing.load_chart().get("workout_types") or {}).get(key) or {}
        if meta.get("header"):
            return meta["header"]
    except (OSError, ValueError):
        pass
    return key


def _add_column(conn, statement: str) -> None:
    try:
        cur = conn.cursor()
        cur.execute(statement)
        conn.commit()
        cur.close()
    except mysql.connector.Error as err:
        conn.rollback()
        if getattr(err, "errno", None) != 1060:
            raise


def ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS roster (
            id INT AUTO_INCREMENT PRIMARY KEY,
            full_name VARCHAR(255) NOT NULL,
            roster_number VARCHAR(32) NULL,
            team_number TINYINT NOT NULL,
            is_coxswain TINYINT(1) NOT NULL DEFAULT 0,
            claimed_by VARCHAR(255) NULL,
            claim_status VARCHAR(16) NOT NULL DEFAULT 'unclaimed',
            UNIQUE KEY uq_roster_full_name (full_name),
            UNIQUE KEY uq_roster_claimed_by (claimed_by)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS season_goals (
            id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(255) NOT NULL,
            goal_kind VARCHAR(32) NOT NULL,
            workout_key VARCHAR(64) NULL,
            target_value DOUBLE NOT NULL,
            title VARCHAR(255) NULL,
            created_at DATETIME NULL,
            KEY idx_season_goals_user (username)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS workout_baselines (
            id INT AUTO_INCREMENT PRIMARY KEY,
            roster_id INT NOT NULL,
            workout_key VARCHAR(64) NOT NULL,
            split_seconds DOUBLE NOT NULL,
            note VARCHAR(255) NULL,
            UNIQUE KEY uq_baseline (roster_id, workout_key)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS team_challenge_points (
            team_number TINYINT PRIMARY KEY,
            points DOUBLE NOT NULL DEFAULT 0
        )
        """
    )
    conn.commit()
    cur.close()

    _add_column(conn, "ALTER TABLE rowing_users ADD COLUMN roster_id INT NULL")
    _add_column(
        conn,
        "ALTER TABLE rowing_users ADD COLUMN account_status VARCHAR(16) NOT NULL DEFAULT 'approved'",
    )
    workout_columns_ready = True
    for statement in (
        "ALTER TABLE erg_workouts ADD COLUMN machine VARCHAR(16) NOT NULL DEFAULT 'rower'",
        "ALTER TABLE erg_workouts ADD COLUMN entry_status VARCHAR(16) NOT NULL DEFAULT 'accepted'",
        "ALTER TABLE erg_workouts ADD COLUMN interval_splits TEXT NULL",
        "ALTER TABLE erg_workouts ADD COLUMN logbook_url VARCHAR(512) NULL",
        "ALTER TABLE erg_workouts ADD COLUMN evidence_path VARCHAR(512) NULL",
        "ALTER TABLE erg_workouts ADD COLUMN break_workout_key VARCHAR(64) NULL",
        "ALTER TABLE erg_workouts ADD COLUMN created_at DATETIME NULL",
    ):
        try:
            _add_column(conn, statement)
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1146:
                raise
            workout_columns_ready = False
            break
    if workout_columns_ready:
        _schema_ready = True


def seed_roster(conn) -> None:
    """Insert roster names that are not already stored. Does not overwrite team or number."""
    global _roster_seeded
    ensure_schema(conn)
    if _roster_seeded:
        return
    cur = conn.cursor()
    for row in load_config().get("roster") or []:
        cur.execute(
            """
            INSERT INTO roster (full_name, roster_number, team_number, is_coxswain, claim_status)
            VALUES (%s, NULL, %s, %s, 'unclaimed')
            ON DUPLICATE KEY UPDATE full_name = full_name
            """,
            (row["full_name"], int(row["team"]), 1 if row.get("is_coxswain") else 0),
        )
    conn.commit()
    cur.close()
    _roster_seeded = True


def unclaimed_roster(conn) -> list[dict]:
    seed_roster(conn)
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """
        SELECT id, full_name, roster_number, team_number, is_coxswain
        FROM roster
        WHERE claim_status = 'unclaimed'
        ORDER BY full_name
        """
    )
    rows = cur.fetchall()
    cur.close()
    return rows


def account_row(conn, username: str) -> dict | None:
    ensure_schema(conn)
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """
        SELECT username, account_status, roster_id, is_coxswain, two_k_seconds
        FROM rowing_users
        WHERE username = %s
        """,
        (username,),
    )
    row = cur.fetchone()
    cur.close()
    return row


def logging_block_message(conn, username: str) -> str | None:
    row = account_row(conn, username)
    if row is None:
        return "Account not found."
    status = (row.get("account_status") or "approved").lower()
    if status != "approved":
        return (
            "This account is not approved yet. "
            "An admin can approve it from the roster before sessions can be logged."
        )
    return None


def _as_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value)[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _intervals(raw) -> tuple[float, ...]:
    if not raw:
        return ()
    if isinstance(raw, (list, tuple)):
        return tuple(float(part) for part in raw)
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(float(part) for part in parsed)


def load_world(conn) -> dict:
    """Members, sessions, and challenge points used by the scoring module."""
    seed_roster(conn)
    config = load_config()
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """
        SELECT r.id, r.full_name, r.roster_number, r.team_number, r.is_coxswain,
               r.claimed_by, r.claim_status, u.two_k_seconds, u.account_status
        FROM roster r
        LEFT JOIN rowing_users u ON u.username = r.claimed_by
        ORDER BY r.team_number, r.full_name
        """
    )
    roster_rows = cur.fetchall()
    cur.execute(
        "SELECT roster_id, workout_key, split_seconds, note FROM workout_baselines"
    )
    baselines: dict[int, dict[str, float]] = {}
    baseline_notes: dict[tuple[int, str], str] = {}
    for row in cur.fetchall():
        baselines.setdefault(int(row["roster_id"]), {})[row["workout_key"]] = float(row["split_seconds"])
        if row.get("note"):
            baseline_notes[(int(row["roster_id"]), row["workout_key"])] = row["note"]
    cur.execute("SELECT team_number, points FROM team_challenge_points")
    challenges = {int(row["team_number"]): float(row["points"] or 0) for row in cur.fetchall()}
    cur.execute(
        """
        SELECT w.id, w.username, w.workout_date, w.distance_meters, w.avg_split_seconds,
               w.duration_seconds, w.machine, w.entry_status, w.break_workout_key, w.workout_key,
               w.created_at, w.interval_splits, w.label, w.logbook_url, r.id AS roster_id
        FROM erg_workouts w
        JOIN roster r ON r.claimed_by = w.username AND r.claim_status = 'approved'
        """
    )
    workout_rows = cur.fetchall()
    cur.close()

    members = []
    approved_usernames = {}
    for row in roster_rows:
        two_k = row.get("two_k_seconds")
        members.append(
            Member(
                member_id=str(row["id"]),
                name=row["full_name"],
                team_number=int(row["team_number"]),
                is_coxswain=bool(row["is_coxswain"]),
                two_k_split_seconds=(float(two_k) / 4.0) if two_k else None,
                coach_baselines=baselines.get(int(row["id"]), {}),
            )
        )
        if row.get("claim_status") == "approved" and row.get("claimed_by"):
            approved_usernames[row["claimed_by"]] = str(row["id"])

    sessions = []
    for row in workout_rows:
        roster_id = str(row["roster_id"])
        created = _as_date(row.get("created_at"))
        sessions.append(
            Session(
                rower_id=roster_id,
                session_date=_as_date(row["workout_date"]) or today_local(),
                meters=float(row["distance_meters"] or 0),
                workout_type=row.get("break_workout_key") or row.get("workout_key") or None,
                avg_split_seconds=(
                    float(row["avg_split_seconds"]) if row.get("avg_split_seconds") is not None else None
                ),
                machine=row.get("machine") or "rower",
                status=row.get("entry_status") or "accepted",
                submitted_on=created,
                session_id=str(row["id"]),
                interval_splits=_intervals(row.get("interval_splits")),
                label=row.get("label") or None,
                duration_seconds=(
                    float(row["duration_seconds"]) if row.get("duration_seconds") is not None else None
                ),
            )
        )

    start, end, deadline = window_bounds(config)
    board = break_scoring.build_competition(
        members,
        sessions,
        challenges,
        window_start=start,
        window_end=end,
        log_deadline=deadline,
        recommended=recommended_keys(config),
        scoring=config.get("scoring") or {},
        today=today_local(),
    )
    return {
        "config": config,
        "roster": roster_rows,
        "sessions": sessions,
        "raw_workouts": workout_rows,
        "challenges": challenges,
        "baselines": baselines,
        "baseline_notes": baseline_notes,
        "board": board,
        "approved_usernames": approved_usernames,
    }


def roster_for_user(world: dict, username: str) -> dict | None:
    for row in world["roster"]:
        if row.get("claimed_by") == username and row.get("claim_status") == "approved":
            return row
    return None


def individual_row(world: dict, roster_id: int) -> dict | None:
    for row in world["board"]["individuals"]:
        if row["member"].member_id == str(roster_id):
            return row
    return None


def scope_choice(requested: str | None, phase: str) -> str:
    if requested in {"window", "all"}:
        return requested
    return break_scoring.default_individual_scope(phase)


def progress_for_scope(individual: dict, scope: str) -> dict:
    if scope == "window":
        return individual["window_progress"]
    return individual["all_time_progress"]


def meters_for_scope(individual: dict, scope: str) -> float:
    if scope == "window":
        return individual["window_meters"]
    return individual["all_time_meters"]


def workouts_for_scope(individual: dict, scope: str) -> int:
    if scope == "window":
        return individual["window_workouts"]
    return individual["all_time_workouts"]


def detail_for(world: dict, roster_id: int, scope: str) -> dict | None:
    individual = individual_row(world, roster_id)
    if individual is None:
        return None
    config = world["config"]
    start, end, _deadline = window_bounds(config)
    member = individual["member"]
    sessions = world["sessions"]
    keys = []
    seen: set[str] = set()
    for session in sessions:
        if session.rower_id != member.member_id or not session.workout_type or session.workout_type in seen:
            continue
        seen.add(session.workout_type)
        keys.append(session.workout_type)
    charts = []
    for key in keys:
        points = break_scoring.series_for_type(
            member,
            sessions,
            key,
            scope=scope,
            window_start=start,
            window_end=end,
        )
        charts.append({"key": key, "name": workout_name(key, config), "points": points})
    return {
        "individual": individual,
        "progress": progress_for_scope(individual, scope),
        "meters": meters_for_scope(individual, scope),
        "workouts": workouts_for_scope(individual, scope),
        "weekly": break_scoring.weekly_meters(
            member, sessions, scope=scope, window_start=start, window_end=end
        ),
        "bests": break_scoring.personal_bests(
            member, sessions, scope=scope, window_start=start, window_end=end
        ),
        "charts": charts,
        "excluded": _excluded_for_member(member, sessions),
    }


def _excluded_for_member(member: Member, sessions: list[Session]) -> list[dict]:
    rows = []
    for session in sessions:
        if session.rower_id != member.member_id:
            continue
        reason = break_scoring.excluded_reason(session)
        if reason and not reason.startswith("Flagged"):
            rows.append(
                {
                    "date": session.session_date,
                    "meters": session.meters,
                    "reason": reason,
                    "workout_type": session.workout_type,
                }
            )
    rows.sort(key=lambda row: row["date"], reverse=True)
    return rows


def goal_snapshot(goals: list[dict], individual_sessions: list[Session], today: date) -> list[dict]:
    """Season goals ignore the break window. Counted RowErg sessions only."""
    week = break_scoring.week_start(today)
    week_end = week.fromordinal(week.toordinal() + 6)
    counted = [s for s in individual_sessions if break_scoring.counts_as_erg(s)]
    this_week = [s for s in counted if week <= s.session_date <= week_end]
    snapshots = []
    for goal in goals:
        kind = goal["goal_kind"]
        target = float(goal["target_value"])
        current = None
        met = False
        detail = ""
        if kind == "weekly_meters":
            current = sum(float(s.meters or 0) for s in this_week)
            met = current >= target
            detail = f"{int(round(current))} m this week"
        elif kind == "workouts_per_week":
            current = float(len(this_week))
            met = current >= target
            detail = f"{int(current)} workouts this week"
        elif kind == "target_split":
            typed = [
                s
                for s in counted
                if s.workout_type == goal.get("workout_key") and break_scoring.effective_split(s) is not None
            ]
            typed.sort(key=lambda s: (s.session_date, s.session_id or ""))
            if typed:
                current = break_scoring.effective_split(typed[-1])
                met = current is not None and current <= target
                detail = "most recent counted session"
            else:
                detail = "no counted session of this workout yet"
        snapshots.append(
            {
                "goal": goal,
                "current": current,
                "met": met,
                "detail": detail,
                "week_start": week,
            }
        )
    return snapshots


def member_sessions(world: dict, roster_id: int) -> list[Session]:
    key = str(roster_id)
    return [s for s in world["sessions"] if s.rower_id == key]


def find_duplicate(conn, username: str, session_date: date, workout_type: str, meters: int | None, ignore_id: int | None = None) -> int | None:
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """
        SELECT id, workout_date, distance_meters, break_workout_key, workout_key, entry_status
        FROM erg_workouts
        WHERE username = %s AND workout_date = %s
        """,
        (username, session_date),
    )
    rows = cur.fetchall()
    cur.close()
    existing = []
    for row in rows:
        if ignore_id is not None and int(row["id"]) == int(ignore_id):
            continue
        identity = row.get("break_workout_key") or row.get("workout_key") or ""
        existing.append(
            Session(
                rower_id=username,
                session_date=_as_date(row["workout_date"]) or session_date,
                meters=float(row["distance_meters"] or 0),
                workout_type=identity,
                status=row.get("entry_status") or "accepted",
                session_id=str(row["id"]),
            )
        )
    candidate = Session(
        rower_id=username,
        session_date=session_date,
        meters=float(meters or 0),
        workout_type=workout_type or "",
        session_id=None,
    )
    if break_scoring.is_blocking_duplicate(existing, candidate):
        for row in rows:
            if ignore_id is not None and int(row["id"]) == int(ignore_id):
                continue
            identity = row.get("break_workout_key") or row.get("workout_key") or ""
            if identity == (workout_type or "") and int(row["distance_meters"] or 0) == int(meters or 0):
                if (row.get("entry_status") or "accepted") != "rejected":
                    return int(row["id"])
    return None


_LOGBOOK_RE = re.compile(r"^https?://", re.I)


def clean_logbook_url(value: str | None) -> str | None:
    text = (value or "").strip()
    if not text:
        return None
    if len(text) > 512 or not _LOGBOOK_RE.match(text):
        raise ValueError("Logbook link must start with http:// or https://.")
    return text


def parse_interval_text(text: str | None, parse_split) -> tuple[float, ...]:
    raw = (text or "").replace(",", "\n")
    parts = [part.strip() for part in raw.splitlines() if part.strip()]
    return tuple(float(parse_split(part)) for part in parts)


def save_evidence(file_storage) -> str | None:
    """Store an optional screenshot under data/session_uploads. Returns the path."""
    import secrets

    if file_storage is None or not getattr(file_storage, "filename", ""):
        return None
    ext = Path(file_storage.filename).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        raise ValueError("Screenshot must be a JPG, PNG, WEBP, or GIF.")
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    path = UPLOAD_DIR / f"{secrets.token_hex(16)}{ext}"
    file_storage.save(path)
    if path.stat().st_size > 8 * 1024 * 1024:
        path.unlink(missing_ok=True)
        raise ValueError("Screenshot must be 8 MB or smaller.")
    return str(path)


def evidence_file(stored: str | None) -> Path | None:
    if not stored:
        return None
    path = Path(stored).resolve()
    root = UPLOAD_DIR.resolve()
    if path != root and root not in path.parents:
        return None
    if not path.is_file():
        return None
    return path


def chart_line(points: list[dict]) -> dict | None:
    if len(points) < 2:
        return None
    splits = [float(point["split"]) for point in points]
    low, high = min(splits), max(splits)
    span = (high - low) or 1.0
    width, height = 360, 88
    coords = []
    last_index = len(points) - 1
    for index, point in enumerate(points):
        x = 8 + index * ((width - 16) / last_index)
        y = 8 + ((float(point["split"]) - low) / span) * (height - 16)
        coords.append(f"{x:.1f},{y:.1f}")
    return {"points": " ".join(coords), "width": width, "height": height}


def scoring_blurb(config: dict) -> str:
    scoring = config.get("scoring") or {}
    mileage = float(scoring.get("mileage_points", 50))
    progress = float(scoring.get("progress_points", 20))
    challenge = float(scoring.get("challenge_points", 30))
    cap = float(scoring.get("improvement_cap", 0.15))
    recent = int(scoring.get("recent_sessions", 3))
    pace = float(scoring.get("pace_weight", 0.7))
    consistency = float(scoring.get("consistency_weight", 0.3))
    total = mileage + progress + challenge
    return (
        f"Overall score is out of {total:.0f}. "
        f"Mileage ({mileage:.0f}) is {mileage:.0f} × (this team's average meters per counted member "
        f"÷ the highest team's average). A coxswain with no RowErg meters is left out of the average; "
        f"a rower with zero meters stays in it. "
        f"Progress ({progress:.0f}) averages rowers who have a baseline and a later threshold session "
        f"of the same type, then scales the same way. "
        f"Only threshold pieces such as 4x10 count. Steady-state rows and any session slower than "
        f"1:50 /500m are left out. "
        f"Pace is the percent change in split versus that baseline, capped at ±{cap:.0%}, "
        f"using the average of the last {recent} sessions. No change scores the middle of the scale. "
        f"Challenges ({challenge:.0f}) are one number per team, entered by an admin. "
        f"Only accepted RowErg sessions dated inside the window count toward team scores."
    )


def display_roster_option(row: dict) -> str:
    name = row["full_name"]
    number = (row.get("roster_number") or "").strip() if isinstance(row.get("roster_number"), str) else row.get("roster_number")
    bits = [name]
    if number:
        bits.append(f"#{number}")
    if row.get("is_coxswain"):
        bits.append("cox")
    if len(bits) == 1:
        return name
    return name + " · " + " · ".join(str(bit) for bit in bits[1:])
