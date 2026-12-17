"""Serve the USD-Rowing login page with MySQL-backed authentication."""

import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import smtplib
import ssl
import subprocess
import threading
import time
from datetime import date, datetime, timedelta, timezone
from datetime import date as date_class  # alias used in goals_list for clarity
from email.message import EmailMessage
from functools import wraps
from pathlib import Path

import mysql.connector
from flask import Flask, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from scripts import ocr_processor, pacing
from scripts.database import get_db_connection


def verify_password(stored: str | None, provided: str) -> bool:
    """Accept Werkzeug password hashes or legacy plain text stored in the database."""
    if not stored or not provided:
        return False
    if check_password_hash(stored, provided):
        return True
    if len(stored) != len(provided):
        return False
    return secrets.compare_digest(stored, provided)


USD_EMAIL_SUFFIX = "@sandiego.edu"
MIN_PASSWORD_LENGTH = 8
RESET_TOKEN_HOURS = 1
RESET_TOKEN_MAX_PER_HOUR = 3
RESET_SENT_MESSAGE = (
    "If that USD email has an account, a reset link is on its way. It expires in one hour."
)
_password_reset_table_ready = False


def _password_rule_error(password: str, confirm: str) -> str | None:
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if password != confirm:
        return "Passwords do not match."
    return None


def _hash_reset_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def smtp_mail_enabled() -> bool:
    return bool(os.environ.get("SMTP_HOST", "").strip())


def _ensure_password_reset_table(conn) -> None:
    """Store only a hash of each reset link, never the link itself."""
    global _password_reset_table_ready
    if _password_reset_table_ready:
        return
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS password_reset_tokens (
            id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(255) NOT NULL,
            token_hash CHAR(64) NOT NULL,
            expires_at DATETIME NOT NULL,
            used_at DATETIME NULL,
            created_at DATETIME NOT NULL,
            UNIQUE KEY uq_password_reset_token (token_hash),
            KEY idx_password_reset_user (username, created_at)
        )
        """
    )
    conn.commit()
    cur.close()
    _password_reset_table_ready = True


def _reset_email_url(token: str) -> str:
    configured = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        return f"{configured}{url_for('reset_password', token=token)}"
    return url_for("reset_password", token=token, _external=True)


def _send_password_reset_email(to_addr: str, reset_url: str) -> None:
    host = os.environ.get("SMTP_HOST", "").strip()
    if not host:
        raise RuntimeError("SMTP is not configured")
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("SMTP_FROM", "").strip() or user
    if not sender:
        raise RuntimeError("Set SMTP_FROM or SMTP_USER so reset email has a sender.")
    use_ssl = os.environ.get("SMTP_USE_SSL", "").strip().lower() in {"1", "true", "yes"}
    use_tls = os.environ.get("SMTP_USE_TLS", "1").strip().lower() not in {"0", "false", "no"}

    message = EmailMessage()
    message["Subject"] = "Reset your USD Men's Rowing password"
    message["From"] = sender
    message["To"] = to_addr
    message.set_content(
        "A password reset was requested for your USD Men's Rowing account.\n\n"
        "Open this link within one hour to choose a new password:\n"
        f"{reset_url}\n\n"
        "If you did not request this, you can ignore this email. "
        "Your password will stay the same.\n"
    )

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=20, context=ssl.create_default_context()) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(message)
        return

    with smtplib.SMTP(host, port, timeout=20) as smtp:
        smtp.ehlo()
        if use_tls:
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        if user:
            smtp.login(user, password)
        smtp.send_message(message)


def _save_password(cur, username: str, password: str) -> None:
    cur.execute(
        "UPDATE rowing_users SET password = %s WHERE username = %s",
        (generate_password_hash(password), username),
    )
    if cur.rowcount != 1:
        raise ValueError("Password was not updated.")


# Typical %max-HR zone ceilings for max HR ~190 (college-aged athlete); users can edit.
DEFAULT_HR_ZONE_MAX_BPM = (114, 133, 152, 171, 190)
REGISTER_TEMPLATE_CTX = {
    "min_password_length": MIN_PASSWORD_LENGTH,
    "hr_zones_default": DEFAULT_HR_ZONE_MAX_BPM,
}


def is_valid_usd_email(email: str) -> bool:
    email = email.strip()
    return bool(email) and email.lower().endswith(USD_EMAIL_SUFFIX.lower())


def format_minutes(minutes: float) -> str:
    """Format a duration in minutes as 'Xh Ym' or 'X min'."""
    minutes = max(0.0, float(minutes))
    if minutes < 60:
        return f"{minutes:.0f} min"
    h = int(minutes // 60)
    m = int(minutes % 60)
    if m == 0:
        return f"{h}h"
    return f"{h}h {m}m"


app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-change-me")
app.jinja_env.globals["format_split"] = pacing.format_split
app.jinja_env.globals["format_minutes"] = format_minutes
app.jinja_env.globals["format_pace_score"] = pacing.format_pace_score
app.jinja_env.globals["is_steady_workout"] = pacing.is_steady_state_workout
app.jinja_env.globals["effective_workout_duration"] = pacing.effective_workout_duration
app.jinja_env.globals["min_password_length"] = MIN_PASSWORD_LENGTH

COXSWAIN_WEEKLY_TARGET = 5


@app.context_processor
def inject_admin_flag():
    return {"is_admin": is_admin()}


@app.context_processor
def inject_coxswain_access():
    return {
        "has_coxswain_access": has_coxswain_access(),
        "coxswain_weekly_target": COXSWAIN_WEEKLY_TARGET,
    }


_AUTO_OCR_INTERVAL_SECONDS = max(15, int(os.environ.get("AUTO_OCR_INTERVAL_SECONDS", "45")))


def _auto_ocr_loop() -> None:
    while True:
        time.sleep(_AUTO_OCR_INTERVAL_SECONDS)
        if os.environ.get("AUTO_OCR", "1") == "0":
            continue
        try:
            result = ocr_processor.process_all_pending()
            if result["processed"] or result.get("linked"):
                print(
                    f"Auto OCR: processed {result['processed']} scan(s), "
                    f"linked {result.get('linked', 0)} to accounts"
                )
        except Exception as err:  # noqa: BLE001
            print(f"Auto OCR error: {err}")


def _start_auto_ocr_poller() -> None:
    if os.environ.get("AUTO_OCR", "1") == "0":
        return
    thread = threading.Thread(target=_auto_ocr_loop, daemon=True, name="auto-ocr")
    thread.start()


# Skip Flask debug-reloader parent to avoid duplicate pollers.
_is_debug_reloader_parent = (
    os.environ.get("WERKZEUG_RUN_MAIN") is None and os.environ.get("FLASK_DEBUG") == "1"
)
if not _is_debug_reloader_parent:
    _start_auto_ocr_poller()

TRACKER_TABLES_MSG = (
    "Tracker tables are missing. Apply schema.sql to your MySQL database to enable goals and workouts."
)


def _ensure_goal_completion_column(conn) -> None:
    """Add is_completed column to erg_goals if it doesn't exist yet."""
    try:
        cur = conn.cursor()
        cur.execute(
            "ALTER TABLE erg_goals ADD COLUMN is_completed TINYINT(1) NOT NULL DEFAULT 0"
        )
        conn.commit()
        cur.close()
    except mysql.connector.Error as err:
        if getattr(err, "errno", None) != 1060:  # 1060 = Duplicate column name
            raise
        conn.rollback()


def _ensure_user_profile_columns(conn) -> None:
    """Add optional athlete profile columns to rowing_users if missing."""
    alters = (
        "ALTER TABLE rowing_users ADD COLUMN two_k_seconds INT NULL",
        "ALTER TABLE rowing_users ADD COLUMN six_k_seconds INT NULL",
        "ALTER TABLE rowing_users ADD COLUMN is_coxswain TINYINT(1) NOT NULL DEFAULT 0",
        "ALTER TABLE rowing_users ADD COLUMN hr_zone1_max SMALLINT UNSIGNED NULL",
        "ALTER TABLE rowing_users ADD COLUMN hr_zone2_max SMALLINT UNSIGNED NULL",
        "ALTER TABLE rowing_users ADD COLUMN hr_zone3_max SMALLINT UNSIGNED NULL",
        "ALTER TABLE rowing_users ADD COLUMN hr_zone4_max SMALLINT UNSIGNED NULL",
        "ALTER TABLE rowing_users ADD COLUMN hr_zone5_max SMALLINT UNSIGNED NULL",
    )
    for stmt in alters:
        try:
            cur = conn.cursor()
            cur.execute(stmt)
            conn.commit()
            cur.close()
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1060:
                raise
            conn.rollback()


def _registration_form_values() -> dict[str, str]:
    """Sticky values for the register form (defaults on GET, submitted on POST)."""
    z = DEFAULT_HR_ZONE_MAX_BPM

    def zone_field(i: int) -> str:
        key = f"hr_zone{i}_max"
        if request.method == "POST":
            return (request.form.get(key) or "").strip()
        return str(z[i - 1])

    if request.method == "POST":
        is_coxswain = (request.form.get("is_coxswain") or "").strip()
        no_erg_times = request.form.get("no_erg_times") == "1"
    else:
        is_coxswain = ""
        no_erg_times = False

    return {
        "two_k": (request.form.get("two_k", "") or "").strip() if request.method == "POST" else "",
        "six_k": (request.form.get("six_k", "") or "").strip() if request.method == "POST" else "",
        "is_coxswain": is_coxswain,
        "no_erg_times": no_erg_times,
        "hr_zone1_max": zone_field(1),
        "hr_zone2_max": zone_field(2),
        "hr_zone3_max": zone_field(3),
        "hr_zone4_max": zone_field(4),
        "hr_zone5_max": zone_field(5),
    }


def _parse_optional_erg_time(raw: str, kind: str) -> tuple[int | None, str | None]:
    """Parse an optional erg test time; return (seconds, user-facing error)."""
    text = (raw or "").strip()
    if not text:
        return None, None
    try:
        seconds = int(round(pacing.parse_erg_test_time(text)))
    except ValueError:
        example = "6:45.0" if kind == "2k" else "21:30.0"
        return None, f"Enter a valid current {kind} time (for example {example})."
    err = pacing.validate_erg_test_seconds(seconds, kind)
    if err:
        return None, err
    return seconds, None


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user"):
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


# Admin access: an email listed in ADMIN_EMAILS, the Jack Conley or Jack Roach
# roster account, or any coxswain who has registered and been linked.
_ADMIN_EMAILS: set[str] = {
    e.strip().lower()
    for e in os.environ.get("ADMIN_EMAILS", "").split(",")
    if e.strip()
}
_ROSTER_ADMIN_NAMES = frozenset({"jack conley", "jack roach"})


def roster_name_is_admin(full_name: str | None, is_coxswain) -> bool:
    if is_coxswain:
        return True
    return (full_name or "").strip().lower() in _ROSTER_ADMIN_NAMES


def _roster_grants_admin(username: str) -> bool:
    cached = getattr(g, "_roster_admin", None)
    if cached is not None:
        return cached
    granted = False
    conn = get_db_connection()
    if conn is not None:
        try:
            cur = conn.cursor(dictionary=True)
            cur.execute(
                """
                SELECT r.full_name, r.is_coxswain
                FROM rowing_users u
                JOIN roster r ON r.id = u.roster_id AND r.claimed_by = u.username
                WHERE u.username = %s
                """,
                (username,),
            )
            row = cur.fetchone()
            cur.close()
            granted = bool(row and roster_name_is_admin(row.get("full_name"), row.get("is_coxswain")))
        except mysql.connector.Error:
            granted = False
        finally:
            conn.close()
    g._roster_admin = granted
    return granted


def is_admin() -> bool:
    user = session.get("user", "")
    if not user:
        return False
    if user.lower() in _ADMIN_EMAILS:
        return True
    return _roster_grants_admin(user)


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user"):
            return redirect(url_for("login"))
        if not is_admin():
            flash("Admin access required.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)

    return wrapped


_workout_verification_columns_ready = False


def _ensure_workout_verification_columns(conn) -> None:
    """Add coxswain verification columns to erg_workouts if missing."""
    global _workout_verification_columns_ready
    if _workout_verification_columns_ready:
        return
    alters = (
        "ALTER TABLE erg_workouts ADD COLUMN verified_at DATETIME NULL",
        "ALTER TABLE erg_workouts ADD COLUMN verified_by VARCHAR(255) NULL",
    )
    for stmt in alters:
        try:
            cur = conn.cursor()
            cur.execute(stmt)
            conn.commit()
            cur.close()
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1060:
                raise
            conn.rollback()
    _workout_verification_columns_ready = True


def _current_user_is_coxswain() -> bool:
    user = session.get("user")
    if not user:
        return False
    conn = get_db_connection()
    if conn is None:
        return False
    try:
        _ensure_user_profile_columns(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT is_coxswain FROM rowing_users WHERE username = %s",
            (user,),
        )
        row = cur.fetchone()
        cur.close()
        return bool(row and row.get("is_coxswain"))
    except mysql.connector.Error:
        return False
    finally:
        conn.close()


def has_coxswain_access() -> bool:
    """Coxswain accounts and admins can open the team workspace."""
    if not session.get("user"):
        return False
    return is_admin() or _current_user_is_coxswain()


def coxswain_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user"):
            return redirect(url_for("login"))
        if not has_coxswain_access():
            flash("Coxswain workspace access required.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)

    return wrapped


def _week_bounds_mon_sun(ref: date) -> tuple[date, date]:
    """Monday–Sunday bounds for the week containing ref."""
    start = ref - timedelta(days=ref.weekday())
    return start, start + timedelta(days=6)


def _parse_week_param(raw: str | None, today: date) -> tuple[date, date]:
    if raw:
        try:
            ref = date.fromisoformat(raw[:10])
            return _week_bounds_mon_sun(ref)
        except ValueError:
            pass
    return _week_bounds_mon_sun(today)


def _display_name(username: str) -> str:
    return username.split("@")[0] if "@" in username else username


_PRIVATE_SCAN_ACTIVE_SECONDS = 45 * 60
_SCRAPER_HEARTBEAT_SECONDS = 150


def _ensure_private_scan_table(conn) -> None:
    """Queue of per-athlete WhatsApp imports. The scraper claims these rows."""
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS private_scan_requests (
            id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(255) NOT NULL,
            phone VARCHAR(30) NOT NULL,
            weeks INT NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'queued',
            saved_count INT NOT NULL DEFAULT 0,
            note VARCHAR(500) NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            started_at DATETIME NULL,
            finished_at DATETIME NULL
        )
        """
    )
    conn.commit()
    try:
        cur.execute(
            "ALTER TABLE private_scan_requests ADD COLUMN started_at DATETIME NULL"
        )
        conn.commit()
    except mysql.connector.Error as err:
        if getattr(err, "errno", None) != 1060:
            raise
        conn.rollback()
    cur.close()


def _latest_private_scan(conn, username: str):
    _ensure_private_scan_table(conn)
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """
        SELECT id, phone, weeks, status, saved_count, note, created_at, started_at, finished_at,
               TIMESTAMPDIFF(SECOND, created_at, NOW()) AS age_seconds,
               TIMESTAMPDIFF(SECOND, started_at, NOW()) AS running_seconds,
               TIMESTAMPDIFF(SECOND, finished_at, NOW()) AS finished_seconds
        FROM private_scan_requests
        WHERE username = %s
        ORDER BY id DESC
        LIMIT 1
        """,
        (username,),
    )
    row = cur.fetchone()
    cur.close()
    return row


_WA_DIR = Path(__file__).resolve().parent / "wa_scraper"
_WA_LOGIN = _WA_DIR / "wa_login.json"
_WA_QR = _WA_DIR / "wa_login.png"


def _wake_private_scan() -> None:
    """Ask the running scraper to claim the queue now, instead of waiting for its timer."""
    wake = _WA_DIR / "private_scan.wake"
    try:
        wake.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
    except OSError as err:
        print(f"Private scan wake failed: {err}")


_WA_LOG = _WA_DIR / "scraper.log"
_WA_START_LOCK = _WA_DIR / ".start_lock"
_WA_GROUP_SCRAPE = _WA_DIR / "group_scrape.request"
_WA_REAUTH = _WA_DIR / "reauth.request"
_WA_SESSION = _WA_DIR / ".wwebjs_auth" / "session-usdrowing-wa-scraper"
_pid_cache = {"pid": 0, "alive": False, "ours": False, "checked": 0.0}


def _read_wa_file() -> dict:
    if not _WA_LOGIN.is_file():
        return {}
    try:
        loaded = json.loads(_WA_LOGIN.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "error", "message": "Could not read the scraper status file."}
    return loaded if isinstance(loaded, dict) else {}


def _status_age_seconds(loaded: dict):
    updated = loaded.get("updated")
    if not updated:
        return None
    try:
        stamp = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def _status_pid(loaded: dict) -> int:
    try:
        pid = int(loaded.get("pid") or 0)
    except (TypeError, ValueError):
        return 0
    return pid if pid > 0 else 0


def _write_wa_status(status: str, message: str, pid=None, page_open: bool = False) -> None:
    payload = {
        "status": status,
        "message": message,
        "updated": datetime.now(timezone.utc).isoformat(),
        "pid": pid,
        "page_open": page_open,
    }
    _WA_DIR.mkdir(parents=True, exist_ok=True)
    _WA_LOGIN.write_text(json.dumps(payload), encoding="utf-8")


def _append_scraper_log(line: str) -> None:
    try:
        _WA_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        with _WA_LOG.open("a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] [ADMIN] {line}\n")
    except OSError as err:
        print(f"WhatsApp log append failed: {err}")


def _tail_scraper_log(max_lines: int = 180, max_bytes: int = 80000) -> str:
    if not _WA_LOG.is_file():
        return ""
    try:
        size = _WA_LOG.stat().st_size
        with _WA_LOG.open("rb") as handle:
            handle.seek(max(0, size - max_bytes))
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = raw.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]
    return "\n".join(lines[-max_lines:])


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _pid_command_line(pid: int) -> str:
    if pid <= 0:
        return ""
    if os.name == "nt":
        try:
            completed = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return completed.stdout or ""
    proc = Path(f"/proc/{pid}/cmdline")
    try:
        if proc.is_file():
            return proc.read_bytes().replace(b"\0", b" ").decode("utf-8", errors="replace")
    except OSError:
        pass
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout or ""


def _pid_is_scraper(pid: int) -> bool:
    command = _pid_command_line(pid).lower()
    if not command:
        return False
    return "index.js" in command and ("wa_scraper" in command or "node" in command)


def _inspect_pid(pid: int) -> tuple[bool, bool]:
    now = time.time()
    if _pid_cache["pid"] == pid and now - _pid_cache["checked"] < 5:
        return bool(_pid_cache["alive"]), bool(_pid_cache["ours"])
    alive = _pid_alive(pid)
    ours = _pid_is_scraper(pid) if alive else False
    _pid_cache.update({"pid": pid, "alive": alive, "ours": ours, "checked": now})
    return alive, ours


def _clear_pid_cache() -> None:
    _pid_cache["checked"] = 0.0


def _node_binary() -> str | None:
    explicit = (os.environ.get("NODE_BIN") or "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    found = shutil.which("node") or shutil.which("nodejs")
    if found:
        return found
    for candidate in ("/usr/bin/node", "/usr/local/bin/node", "/usr/bin/nodejs"):
        if Path(candidate).is_file():
            return candidate
    return None


def _kill_scraper(pid: int) -> tuple[bool, str]:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as err:
            return False, f"Could not stop process {pid}: {err}"
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            _clear_pid_cache()
            return True, "The scraper had already stopped."
        except OSError as err:
            return False, f"Could not stop process {pid}: {err}"
        for _ in range(20):
            if not _pid_alive(pid):
                break
            time.sleep(0.25)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            time.sleep(0.3)
    _clear_pid_cache()
    if _pid_alive(pid):
        return False, f"Process {pid} is still running."
    return True, "Stopped."


def _kill_orphan_browser() -> None:
    """Close a Chromium left behind by a scraper that already exited."""
    if os.name == "nt":
        script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -like '*session-usdrowing-wa-scraper*' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return
        return
    try:
        subprocess.run(
            ["pkill", "-f", "session-usdrowing-wa-scraper"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return


def _clear_login_qr() -> None:
    try:
        _WA_QR.unlink()
    except OSError:
        pass


def _claim_start_lock() -> bool:
    """True when this request may start a scraper. A live start from the last few seconds holds the lock."""
    try:
        age = time.time() - _WA_START_LOCK.stat().st_mtime
    except OSError:
        age = None
    if age is not None and age < 8:
        loaded = _read_wa_file()
        pid = _status_pid(loaded)
        alive, ours = _inspect_pid(pid) if pid else (False, False)
        if alive and ours:
            return False
    try:
        _WA_START_LOCK.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
    except OSError as err:
        print(f"WhatsApp start lock failed: {err}")
        return False
    return True


def _spawn_scraper() -> tuple[bool, str]:
    node = _node_binary()
    if not node:
        return False, "Node.js is not on the PATH for this web process. Set NODE_BIN to the node executable and try again."
    script = _WA_DIR / "index.js"
    if not script.is_file():
        return False, "wa_scraper/index.js is missing on this server."
    kwargs = {
        "cwd": str(_WA_DIR),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": os.environ.copy(),
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen([node, str(script)], **kwargs)
    except OSError as err:
        try:
            _WA_START_LOCK.unlink()
        except OSError:
            pass
        return False, f"Could not start the scraper: {err}"
    try:
        _write_wa_status(
            "starting",
            "An admin started the scraper. Waiting for it to report.",
            pid=proc.pid,
        )
    except OSError as err:
        print(f"WhatsApp status write failed: {err}")
    _clear_pid_cache()
    return True, "Scraper process started."


def _find_scraper_pids() -> list[int]:
    """Node processes running this scraper's index.js, not the web app."""
    found: list[int] = []
    if os.name == "nt":
        script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -like '*wa_scraper*index.js*' } | "
            "ForEach-Object { $_.ProcessId }"
        )
        try:
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return found
        for line in (completed.stdout or "").splitlines():
            line = line.strip()
            if line.isdigit():
                found.append(int(line))
        return found
    try:
        completed = subprocess.run(
            ["ps", "-eo", "pid,args"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return found
    for line in (completed.stdout or "").splitlines():
        if "wa_scraper" not in line or "index.js" not in line:
            continue
        parts = line.strip().split(None, 1)
        if not parts or not parts[0].isdigit():
            continue
        found.append(int(parts[0]))
    return found


def _stop_recorded_scraper() -> tuple[bool, str]:
    pids = []
    recorded = _status_pid(_read_wa_file())
    if recorded:
        alive, ours = _inspect_pid(recorded)
        if alive and ours:
            pids.append(recorded)
    for pid in _find_scraper_pids():
        if pid not in pids:
            pids.append(pid)
    if not pids:
        return True, "No scraper process was recorded."
    for pid in pids:
        stopped, why = _kill_scraper(pid)
        if not stopped:
            return False, why
    return True, "Stopped."


def _restart_scraper(drop_session: bool) -> tuple[bool, str]:
    if not _claim_start_lock():
        return True, "The scraper was just started. This page updates as soon as it reports."
    stopped, why = _stop_recorded_scraper()
    if not stopped:
        try:
            _WA_START_LOCK.unlink()
        except OSError:
            pass
        return False, why
    _kill_orphan_browser()
    _clear_login_qr()
    try:
        if drop_session:
            _WA_REAUTH.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
            _append_scraper_log(
                "Admin asked for a new WhatsApp login. Starting the scraper without the saved session."
            )
        else:
            try:
                _WA_REAUTH.unlink()
            except OSError:
                pass
            _append_scraper_log("Admin restarted the scraper. The saved login is kept.")
    except OSError as err:
        return False, f"Could not write the scraper request: {err}"
    ok, detail = _spawn_scraper()
    if not ok:
        return False, detail
    if drop_session:
        return True, (
            "The scraper is starting a new login. The QR code shows on this page when WhatsApp sends it, "
            "and the same code is written to the log below."
        )
    return True, "The scraper is restarting with the saved login. The status on this page updates as it connects."


def _mark_whatsapp_offline() -> tuple[bool, str]:
    stopped, why = _stop_recorded_scraper()
    if not stopped:
        return False, why
    _kill_orphan_browser()
    _clear_login_qr()
    try:
        _WA_REAUTH.unlink()
    except OSError:
        pass
    try:
        _write_wa_status(
            "offline",
            "An admin stopped the scraper and marked WhatsApp as logged out. The saved login is still on disk until you sign in again.",
        )
    except OSError as err:
        return False, f"Could not update the status file: {err}"
    _append_scraper_log("Admin stopped the scraper and marked WhatsApp as logged out.")
    _clear_pid_cache()
    return True, (
        "WhatsApp is marked logged out and the scraper is stopped. "
        "The saved login is still on disk. Restart the scraper to use it, or sign in again to replace it."
    )


def _ensure_scraper_running() -> tuple[bool, str]:
    loaded = _read_wa_file()
    status = str(loaded.get("status") or "offline")
    age = _status_age_seconds(loaded)
    fresh = age is not None and age <= _SCRAPER_HEARTBEAT_SECONDS
    pid = _status_pid(loaded)
    alive, ours = _inspect_pid(pid) if pid else (False, False)
    if alive and not ours:
        return False, (
            f"Process {pid} is running, but it does not look like this scraper, so a second one was not started."
        )
    page_open = loaded.get("page_open")
    if not isinstance(page_open, bool):
        page_open = None
    verdict, _label, logged_in = _whatsapp_verdict(status, fresh, alive, page_open, False)
    if not pid and _find_scraper_pids():
        alive = True
        verdict, _label, logged_in = _whatsapp_verdict(status, fresh, True, page_open, False)
    if alive and (logged_in or verdict in ("connecting", "needs_qr")):
        if logged_in:
            return True, "The scraper is already running."
        if verdict == "needs_qr":
            return True, "The scraper is waiting for the login code on this page."
        return True, "The scraper is already starting."
    return _restart_scraper(drop_session=False)


def _whatsapp_verdict(status: str, fresh: bool, pid_alive: bool, page_open, has_qr: bool):
    """Return verdict key, short label, and whether WhatsApp is actually logged in."""
    status = status or "offline"
    if not pid_alive:
        if status == "ready":
            return (
                "mismatch",
                "The status file says logged in, but that scraper process is not running.",
                False,
            )
        return "stopped", "Not logged in. The scraper process is stopped.", False
    if status == "ready" and fresh and page_open is not False:
        return "logged_in", "Logged in", True
    if status == "page_closed" or (status == "ready" and page_open is False):
        return (
            "tab_closed",
            "Not logged in. The scraper is running, but the WhatsApp tab is closed.",
            False,
        )
    if status == "qr" or (has_qr and status == "starting"):
        return "needs_qr", "Not logged in. Scan the code below.", False
    if status in ("starting", "authenticated") and fresh:
        return "connecting", "Connecting to WhatsApp.", False
    if status in ("auth_failure", "qr_error", "disconnected"):
        return "rejected", "Not logged in. WhatsApp rejected the saved session.", False
    if not fresh:
        return "stopped", "Not logged in. The scraper process is still there, but it stopped reporting.", False
    return "unknown", "Not logged in.", False


def _recent_private_scans(limit: int = 20) -> tuple[list, str]:
    conn = get_db_connection()
    if conn is None:
        return [], "Database unavailable."
    try:
        _ensure_private_scan_table(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            SELECT id, username, phone, weeks, status, saved_count, note,
                   TIMESTAMPDIFF(SECOND, COALESCE(finished_at, started_at, created_at), NOW()) AS when_seconds
            FROM private_scan_requests
            ORDER BY id DESC
            LIMIT %s
            """,
            (limit,),
        )
        rows = []
        for row in cur.fetchall():
            note = (row.get("note") or "").strip()
            rows.append(
                {
                    "id": int(row["id"]),
                    "username": row.get("username") or "",
                    "phone": row.get("phone") or "",
                    "weeks": int(row.get("weeks") or 0),
                    "status": row.get("status") or "",
                    "saved_count": int(row.get("saved_count") or 0),
                    "note": note[:240],
                    "when": _ago(row.get("when_seconds")) or "just now",
                }
            )
        cur.close()
        return rows, ""
    except mysql.connector.Error as err:
        print(f"WhatsApp scan list error: {err}")
        return [], "Could not read scan requests."
    finally:
        conn.close()


def _requeue_private_scans(scan_id: int | None = None, include_running: bool = False) -> int:
    conn = get_db_connection()
    if conn is None:
        return 0
    statuses = ("error", "running") if include_running else ("error",)
    placeholders = ", ".join(["%s"] * len(statuses))
    params: list = list(statuses)
    where_id = ""
    if scan_id is not None:
        where_id = " AND id = %s"
        params.append(scan_id)
    try:
        _ensure_private_scan_table(conn)
        cur = conn.cursor()
        cur.execute(
            f"""
            UPDATE private_scan_requests
            SET status = 'queued', note = NULL, finished_at = NULL, started_at = NULL
            WHERE status IN ({placeholders}){where_id}
            """,
            tuple(params),
        )
        changed = int(cur.rowcount) if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
        cur.close()
        return changed
    except mysql.connector.Error as err:
        conn.rollback()
        print(f"WhatsApp requeue error: {err}")
        return 0
    finally:
        conn.close()


def _whatsapp_admin_snapshot() -> dict:
    loaded = _read_wa_file()
    status = str(loaded.get("status") or "offline")
    age = _status_age_seconds(loaded)
    fresh = age is not None and age <= _SCRAPER_HEARTBEAT_SECONDS
    pid = _status_pid(loaded)
    pid_alive, pid_is_scraper = _inspect_pid(pid) if pid else (False, False)
    page_open = loaded.get("page_open")
    if not isinstance(page_open, bool):
        page_open = None
    has_qr = _WA_QR.is_file() and status == "qr" and pid_alive
    verdict, verdict_label, logged_in = _whatsapp_verdict(
        status, fresh, pid_alive, page_open, has_qr
    )
    scans, scans_error = _recent_private_scans()
    qr_version = 0
    if has_qr:
        try:
            qr_version = int(_WA_QR.stat().st_mtime)
        except OSError:
            qr_version = 0
    return {
        "status": status,
        "message": str(loaded.get("message") or "").strip(),
        "updated": str(loaded.get("updated") or ""),
        "age_label": _ago(age) if age is not None else "",
        "fresh": fresh,
        "pid": pid or None,
        "pid_alive": pid_alive,
        "pid_is_scraper": pid_is_scraper,
        "page_open": page_open,
        "session_saved": _WA_SESSION.is_dir(),
        "has_qr": has_qr,
        "qr_version": qr_version,
        "verdict": verdict,
        "verdict_label": verdict_label,
        "logged_in": logged_in,
        "log_tail": _tail_scraper_log(),
        "node_available": _node_binary() is not None,
        "scans": scans,
        "scans_error": scans_error,
    }


def _ago(seconds) -> str:
    if seconds is None:
        return ""
    seconds = max(0, int(seconds))
    if seconds < 10:
        return "just now"
    if seconds < 60:
        return f"{seconds} seconds ago"
    minutes = seconds // 60
    if minutes < 60:
        unit = "minute" if minutes == 1 else "minutes"
        return f"{minutes} {unit} ago"
    hours = minutes // 60
    unit = "hour" if hours == 1 else "hours"
    return f"{hours} {unit} ago"


def _whatsapp_link_status() -> dict:
    """Whether the scraper process is connected and still reporting."""
    loaded = _read_wa_file()
    status = str(loaded.get("status") or "offline")
    age = _status_age_seconds(loaded)
    fresh = age is not None and age <= _SCRAPER_HEARTBEAT_SECONDS
    pid = _status_pid(loaded)
    pid_alive, _ours = _inspect_pid(pid) if pid else (False, False)
    page_open = loaded.get("page_open")
    if not isinstance(page_open, bool):
        page_open = None
    verdict, verdict_label, logged_in = _whatsapp_verdict(
        status, fresh, pid_alive, page_open, False
    )
    reported = str(loaded.get("message") or "").strip()
    page_closed = verdict == "tab_closed"
    awaiting_qr = verdict == "needs_qr"
    needs_login = verdict in ("needs_qr", "rejected")
    info = {
        "connected": logged_in,
        "status": status,
        "page_closed": page_closed,
        "awaiting_qr": awaiting_qr,
        "needs_login": needs_login,
        "message": "The WhatsApp scraper is not running.",
    }
    if not loaded:
        return info
    if logged_in:
        info["message"] = "WhatsApp is connected."
    elif page_closed:
        info["message"] = (
            "The WhatsApp tab has closed. An admin can restart the scraper from WA Login."
        )
    elif awaiting_qr:
        info["message"] = reported or (
            "WhatsApp needs a new login. The code is on WA Login."
        )
    elif needs_login:
        info["message"] = reported or (
            "WhatsApp needs a new login. An admin can sign in again from WA Login."
        )
    elif verdict == "connecting":
        info["message"] = reported or "WhatsApp is still connecting."
    elif verdict == "mismatch":
        info["message"] = verdict_label
    else:
        info["message"] = "WhatsApp is not connected. An admin can start the scraper from WA Login."
    return info


def _public_scan_note(note: str) -> str:
    text = (note or "").strip()
    if "detached Frame" in text:
        return (
            "The WhatsApp tab was closed, so that attempt did not read the chat. "
            "It will wait for the scraper that is already signed in. A new browser is not started."
        )
    return text


def _private_scan_state(row, link: dict | None = None) -> dict:
    """Plain-language status a logged-in athlete can read without reloading."""
    link = link or _whatsapp_link_status()
    connected = bool(link.get("connected"))
    needs_login = bool(link.get("needs_login"))
    if needs_login:
        lead = link.get("message") or "WhatsApp needs a new login."
    elif link.get("page_closed"):
        lead = (
            "The WhatsApp tab has closed, so a scan cannot read messages until the scraper restarts. "
            "An admin can restart it from WA Login. A request you submit stays queued and starts after that."
        )
    elif connected:
        lead = "WhatsApp is connected. Requesting a scan starts it immediately."
    elif link.get("status") in ("starting", "authenticated"):
        lead = (
            "WhatsApp is still connecting. A request you submit stays queued "
            "and starts on its own as soon as that finishes."
        )
    else:
        lead = (
            "WhatsApp is not connected, so a scan cannot start until the scraper is back. "
            "A request you submit stays queued and starts on its own once it is."
        )

    detail = ""
    kind = "none"
    show_scans_link = False
    busy = False
    if row:
        weeks = int(row.get("weeks") or 1)
        span = f"{weeks} week" if weeks == 1 else f"{weeks} weeks"
        status = row.get("status") or ""
        age = row.get("age_seconds")
        kind = status if status in ("queued", "running", "done", "error") else "error"
        busy = status in ("queued", "running") and (age is None or int(age) < _PRIVATE_SCAN_ACTIVE_SECONDS)
        note = (row.get("note") or "").strip()
        if status == "queued":
            when = _ago(age) or "recently"
            if connected and (age is None or int(age) < 15):
                detail = (
                    f"Last request: the last {span}, asked {when}. "
                    "The scraper was just told to start it."
                )
            elif connected:
                detail = (
                    f"Last request: the last {span}, asked {when}. "
                    "It is still waiting for the scraper to claim it."
                )
            else:
                detail = (
                    f"Last request: the last {span}, asked {when}. "
                    "It is waiting for the WhatsApp connection."
                )
        elif status == "running":
            when = _ago(row.get("running_seconds")) or _ago(age) or "just now"
            detail = f"Reading your messages from the last {span}. Started {when}."
        elif status == "done":
            saved = int(row.get("saved_count") or 0)
            images = f"{saved} new image" if saved == 1 else f"{saved} new images"
            when = _ago(row.get("finished_seconds")) or "just now"
            detail = f"Finished {when}. Saved {images}."
            if note:
                detail += f" {_public_scan_note(note)}"
            detail += " Detected splits show up under My scans once each image is read."
            show_scans_link = True
        else:
            when = _ago(row.get("finished_seconds")) or _ago(age) or "recently"
            detail = f"Could not finish ({when})."
            if note:
                detail += f" {_public_scan_note(note)}"

    return {
        "connected": connected,
        "needs_login": needs_login,
        "page_closed": bool(link.get("page_closed")),
        "awaiting_qr": bool(link.get("awaiting_qr")),
        "busy": busy,
        "lead": lead,
        "detail": detail,
        "kind": kind,
        "show_scans_link": show_scans_link,
    }


def _load_private_scan_state(conn, username: str) -> dict:
    return _private_scan_state(_latest_private_scan(conn, username), _whatsapp_link_status())


def _ensure_whatsapp_phone_column(conn) -> None:
    """Add whatsapp_phone to rowing_users if missing (graceful migration)."""
    try:
        cur = conn.cursor()
        cur.execute(
            "ALTER TABLE rowing_users ADD COLUMN whatsapp_phone VARCHAR(30) NULL"
        )
        conn.commit()
        cur.close()
    except mysql.connector.Error as err:
        if getattr(err, "errno", None) != 1060:  # 1060 = Duplicate column
            raise
        conn.rollback()


_streak_columns_ready = False


def _ensure_streak_columns(conn) -> None:
    """Add streak_count and streak_last_workout_date to rowing_users if missing."""
    global _streak_columns_ready
    if _streak_columns_ready:
        return
    alters = (
        "ALTER TABLE rowing_users ADD COLUMN streak_count INT NOT NULL DEFAULT 0",
        "ALTER TABLE rowing_users ADD COLUMN streak_last_workout_date DATE NULL",
    )
    for stmt in alters:
        try:
            cur = conn.cursor()
            cur.execute(stmt)
            conn.commit()
            cur.close()
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1060:
                raise
            conn.rollback()
    _streak_columns_ready = True


def _update_streak(conn, username: str, workout_date_str: str) -> int:
    """Rebuild the streak from every logged day.

    Same calendar day counts once. A gap of one missed day still continues.
    A longer gap starts the streak over. Imported screenshots count, including
    days logged before this save. workout_date_str is the day just written.
    """
    _ensure_streak_columns(conn)
    try:
        date.fromisoformat(workout_date_str)
    except (ValueError, TypeError):
        pass
    try:
        return ocr_processor.recompute_streak(conn, username)
    except mysql.connector.Error:
        return 0


def _streak_tier(count: int) -> str:
    if count == 0:
        return "zero"
    if count <= 3:
        return "low"
    if count <= 7:
        return "mid"
    if count <= 14:
        return "high"
    return "max"


@app.context_processor
def inject_streak():
    """Inject streak_count and streak_tier into every template context."""
    user = session.get("user")
    if not user:
        return {"streak_count": 0, "streak_tier": "zero"}
    conn = get_db_connection()
    if conn is None:
        return {"streak_count": 0, "streak_tier": "zero"}
    try:
        _ensure_streak_columns(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT streak_count FROM rowing_users WHERE username = %s", (user,)
        )
        row = cur.fetchone()
        cur.close()
        count = int(row["streak_count"] or 0) if row else 0
    except mysql.connector.Error:
        count = 0
    finally:
        conn.close()
    return {"streak_count": count, "streak_tier": _streak_tier(count)}


@app.route("/", methods=["GET", "POST"])
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET" and session.get("user"):
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if not is_valid_usd_email(username):
            flash("Please sign in with your @sandiego.edu email address.", "error")
            return render_template("login.html"), 400

        conn = get_db_connection()
        if conn is None:
            flash("Unable to reach the database. Please try again later.", "error")
            return render_template("login.html"), 503

        try:
            cur = conn.cursor(dictionary=True)
            cur.execute(
                "SELECT username, password FROM rowing_users WHERE LOWER(username) = LOWER(%s)",
                (username,),
            )
            row = cur.fetchone()
            cur.close()
        finally:
            conn.close()

        if not row or not verify_password(row.get("password"), password):
            flash("Invalid email or password.", "error")
            return render_template("login.html"), 401

        session["user"] = row["username"]
        flash("Welcome back.", "success")
        return redirect(url_for("dashboard"))

    return render_template("login.html")


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    mail_on = smtp_mail_enabled()

    def page(status: int = 200):
        return render_template("forgot_password.html", mail_enabled=mail_on), status

    if request.method == "GET":
        return page()

    username = request.form.get("username", "").strip()
    if not is_valid_usd_email(username):
        flash("Enter the @sandiego.edu email on the account.", "error")
        return page(400)

    if not mail_on:
        flash(
            "Password reset email is not set up on this server. Ask an admin to set a new password for you.",
            "error",
        )
        return page(503)

    conn = get_db_connection()
    if conn is None:
        flash("Unable to reach the database. Please try again later.", "error")
        return page(503)

    try:
        _ensure_password_reset_table(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT username FROM rowing_users WHERE LOWER(username) = LOWER(%s)",
            (username.lower(),),
        )
        row = cur.fetchone()
        if not row:
            cur.close()
            flash(RESET_SENT_MESSAGE, "success")
            return page()

        account = row["username"]
        now = _utc_now_naive()
        cur.execute(
            """
            SELECT COUNT(*) AS n
            FROM password_reset_tokens
            WHERE username = %s AND created_at > %s
            """,
            (account, now - timedelta(hours=1)),
        )
        recent = cur.fetchone()
        if recent and int(recent["n"]) >= RESET_TOKEN_MAX_PER_HOUR:
            cur.close()
            flash(RESET_SENT_MESSAGE, "success")
            return page()

        token = secrets.token_urlsafe(32)
        token_hash = _hash_reset_token(token)
        cur.execute(
            """
            UPDATE password_reset_tokens
            SET used_at = %s
            WHERE username = %s AND used_at IS NULL
            """,
            (now, account),
        )
        cur.execute(
            """
            INSERT INTO password_reset_tokens (username, token_hash, expires_at, created_at)
            VALUES (%s, %s, %s, %s)
            """,
            (account, token_hash, now + timedelta(hours=RESET_TOKEN_HOURS), now),
        )
        conn.commit()
        cur.close()
        try:
            _send_password_reset_email(account, _reset_email_url(token))
        except (OSError, smtplib.SMTPException, RuntimeError, ValueError) as err:
            print(f"Password reset email error: {type(err).__name__}")
            try:
                cleanup = conn.cursor()
                cleanup.execute(
                    "UPDATE password_reset_tokens SET used_at = %s WHERE token_hash = %s",
                    (_utc_now_naive(), token_hash),
                )
                conn.commit()
                cleanup.close()
            except mysql.connector.Error as cleanup_err:
                conn.rollback()
                print(f"Password reset cleanup error: {cleanup_err}")
            flash(
                "Could not send the reset email. Ask an admin to set a new password for you.",
                "error",
            )
            return page(502)
    except mysql.connector.Error as err:
        conn.rollback()
        print(f"Password reset error: {err}")
        flash("Could not start a password reset. Please try again.", "error")
        return page(500)
    finally:
        conn.close()

    flash(RESET_SENT_MESSAGE, "success")
    return page()


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token: str):
    if not token or len(token) > 200:
        return render_template("reset_password.html", token_valid=False), 400

    conn = get_db_connection()
    if conn is None:
        flash("Unable to reach the database. Please try again later.", "error")
        return render_template("reset_password.html", token_valid=False), 503

    try:
        _ensure_password_reset_table(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            SELECT username, expires_at, used_at
            FROM password_reset_tokens
            WHERE token_hash = %s
            FOR UPDATE
            """,
            (_hash_reset_token(token),),
        )
        row = cur.fetchone()
        now = _utc_now_naive()
        valid = bool(
            row
            and row["used_at"] is None
            and row["expires_at"] is not None
            and _naive_utc(row["expires_at"]) >= now
        )
        if not valid:
            conn.rollback()
            cur.close()
            if request.method == "POST":
                flash("This reset link is invalid or has expired. Request a new one.", "error")
            return render_template("reset_password.html", token_valid=False), 400

        if request.method == "GET":
            conn.rollback()
            cur.close()
            return render_template("reset_password.html", token_valid=True)

        password = request.form.get("password", "")
        confirm = request.form.get("password_confirm", "")
        rule_error = _password_rule_error(password, confirm)
        if rule_error:
            conn.rollback()
            cur.close()
            flash(rule_error, "error")
            return render_template("reset_password.html", token_valid=True), 400

        cur.execute(
            """
            UPDATE password_reset_tokens
            SET used_at = %s
            WHERE token_hash = %s AND used_at IS NULL
            """,
            (now, _hash_reset_token(token)),
        )
        if cur.rowcount != 1:
            conn.rollback()
            cur.close()
            flash("This reset link is invalid or has expired. Request a new one.", "error")
            return render_template("reset_password.html", token_valid=False), 400

        _save_password(cur, row["username"], password)
        cur.execute(
            """
            UPDATE password_reset_tokens
            SET used_at = %s
            WHERE username = %s AND used_at IS NULL
            """,
            (now, row["username"]),
        )
        conn.commit()
        cur.close()
    except (mysql.connector.Error, ValueError) as err:
        conn.rollback()
        print(f"Password reset confirm error: {err}")
        flash("Could not save the new password. Please try again.", "error")
        return render_template("reset_password.html", token_valid=True), 500
    finally:
        conn.close()

    session.clear()
    flash("Password updated. Sign in with the new password.", "success")
    return redirect(url_for("login"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if session.get("user"):
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        password_confirm = request.form.get("password_confirm", "")

        if not is_valid_usd_email(username):
            flash("Registration requires a @sandiego.edu email address.", "error")
            return render_template(
                "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
            ), 400

        if len(password) < MIN_PASSWORD_LENGTH:
            flash(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.", "error")
            return render_template(
                "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
            ), 400

        if password != password_confirm:
            flash("Passwords do not match.", "error")
            return render_template(
                "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
            ), 400

        try:
            roster_id = int(request.form.get("roster_id") or "")
        except ValueError:
            flash("Choose your name from the team roster. Free-text names are not accepted.", "error")
            return render_template(
                "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
            ), 400

        import competition as competition_mod

        roster_row = None
        roster_conn = get_db_connection()
        if roster_conn is not None:
            try:
                competition_mod.seed_roster(roster_conn)
                roster_cur = roster_conn.cursor(dictionary=True)
                roster_cur.execute(
                    "SELECT id, claim_status, is_coxswain, full_name FROM roster WHERE id = %s",
                    (roster_id,),
                )
                roster_row = roster_cur.fetchone()
                roster_cur.close()
            finally:
                roster_conn.close()
        if not roster_row or roster_row["claim_status"] != "unclaimed":
            flash("That roster name is not available. Pick yourself from the list.", "error")
            return render_template(
                "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
            ), 400

        two_k_raw = (request.form.get("two_k") or "").strip()
        six_k_raw = (request.form.get("six_k") or "").strip()
        no_erg_times = request.form.get("no_erg_times") == "1"
        is_coxswain = bool(roster_row["is_coxswain"])

        two_k_seconds = None
        six_k_seconds = None
        if is_coxswain or no_erg_times:
            if two_k_raw or six_k_raw:
                flash("Leave 2k and 6k blank when you are a coxswain or don't have test times yet.", "error")
                return render_template(
                    "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
                ), 400
        else:
            if not two_k_raw or not six_k_raw:
                flash("Enter your current 2k and 6k times, or check that you don't have them yet.", "error")
                return render_template(
                    "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
                ), 400
            two_k_seconds, err = _parse_optional_erg_time(two_k_raw, "2k")
            if err:
                flash(err, "error")
                return render_template(
                    "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
                ), 400
            six_k_seconds, err = _parse_optional_erg_time(six_k_raw, "6k")
            if err:
                flash(err, "error")
                return render_template(
                    "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
                ), 400

        zone_vals: list[int] = []
        for i in range(1, 6):
            raw = (request.form.get(f"hr_zone{i}_max") or "").strip()
            if not raw:
                flash("Please enter all five heart-rate zone ceilings (bpm), or use the suggested defaults.", "error")
                return render_template(
                    "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
                ), 400
            try:
                zone_vals.append(int(raw))
            except ValueError:
                flash("Heart-rate zones must be whole numbers (beats per minute).", "error")
                return render_template(
                    "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
                ), 400

        for z in zone_vals:
            if z < 50 or z > 230:
                flash("Each zone ceiling should be between 50 and 230 bpm.", "error")
                return render_template(
                    "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
                ), 400

        if not all(zone_vals[i] < zone_vals[i + 1] for i in range(4)):
            flash("Heart-rate zones should increase from zone 1 through zone 5.", "error")
            return render_template(
                "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
            ), 400

        wa_phone_raw = (request.form.get("whatsapp_phone") or "").strip()
        wa_phone = re.sub(r"\D", "", wa_phone_raw) or None

        email_norm = username.lower()
        conn = get_db_connection()
        if conn is None:
            flash("Unable to reach the database. Please try again later.", "error")
            return render_template(
                "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
            ), 503

        cur = None
        try:
            cur = conn.cursor(dictionary=True)
            cur.execute(
                "SELECT 1 FROM rowing_users WHERE LOWER(username) = LOWER(%s)",
                (email_norm,),
            )
            if cur.fetchone():
                flash("An account with this email already exists.", "error")
                return render_template(
                    "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
                ), 409

            _ensure_whatsapp_phone_column(conn)
            competition_mod.ensure_schema(conn)
            insert_profile = (
                "INSERT INTO rowing_users (username, password, two_k_seconds, six_k_seconds, "
                "is_coxswain, hr_zone1_max, hr_zone2_max, hr_zone3_max, hr_zone4_max, "
                "hr_zone5_max, whatsapp_phone, roster_id, account_status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'approved')"
            )
            insert_params = (
                email_norm,
                generate_password_hash(password),
                two_k_seconds,
                six_k_seconds,
                1 if is_coxswain else 0,
                zone_vals[0],
                zone_vals[1],
                zone_vals[2],
                zone_vals[3],
                zone_vals[4],
                wa_phone,
                roster_id,
            )
            try:
                cur.execute(insert_profile, insert_params)
            except mysql.connector.Error as ins_err:
                if getattr(ins_err, "errno", None) == 1054:
                    _ensure_user_profile_columns(conn)
                    cur.execute(insert_profile, insert_params)
                else:
                    raise
            cur.execute(
                """
                UPDATE roster
                SET claimed_by = %s, claim_status = 'approved'
                WHERE id = %s AND claim_status = 'unclaimed'
                """,
                (email_norm, roster_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                flash("That name was just claimed. Pick again.", "error")
                return render_template(
                    "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
                ), 409
            conn.commit()
            linked = 0
            if wa_phone:
                try:
                    linked = ocr_processor.link_unmatched_scans(wa_phone)
                except mysql.connector.Error as link_err:
                    print(f"Scan link error: {link_err}")
            session["user"] = email_norm
            scan_note = ""
            if linked:
                scan_note = f" Linked {linked} earlier workout scan{'s' if linked != 1 else ''}."
            if roster_name_is_admin(roster_row.get("full_name"), roster_row.get("is_coxswain")):
                flash(
                    "Account created, linked to your roster name, and set as an admin." + scan_note,
                    "success",
                )
            else:
                flash("Account created and linked to your roster name." + scan_note, "success")
            return redirect(url_for("dashboard"))
        except mysql.connector.Error as err:
            conn.rollback()
            print(f"Registration database error: {err}")
            flash("Could not complete registration. Please try again.", "error")
            return render_template(
                "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
            ), 500
        finally:
            if cur is not None:
                cur.close()
            conn.close()

    return render_template(
        "register.html", reg_form=_registration_form_values(), **REGISTER_TEMPLATE_CTX
    )


@login_required
@app.route("/dashboard")
def dashboard():
    user = session["user"]
    chart = pacing.load_chart()
    workout_types = chart.get("workout_types", {})
    stats = {"goals": 0, "workouts_week": 0, "steady_minutes_week": 0}
    recent_workouts = []
    primary_goal = None
    goal_plan = None
    current_2k_source = None
    predictions_enabled = False
    is_coxswain = False
    conn = get_db_connection()
    if conn is None:
        flash("Unable to reach the database.", "error")
    else:
        try:
            _ensure_user_profile_columns(conn)
            import competition as competition_mod

            competition_mod.ensure_schema(conn)
            cur = conn.cursor(dictionary=True)
            cur.execute(
                "SELECT two_k_seconds, six_k_seconds, is_coxswain FROM rowing_users WHERE username = %s",
                (user,),
            )
            profile_row = cur.fetchone()
            predictions_enabled = pacing.profile_supports_predictions(profile_row)
            is_coxswain = bool(profile_row and profile_row.get("is_coxswain"))
            profile_two_k = (
                float(profile_row["two_k_seconds"])
                if predictions_enabled and profile_row.get("two_k_seconds") is not None
                else None
            )

            cur.execute(
                "SELECT COUNT(*) AS c FROM erg_goals WHERE username = %s AND is_completed = 0",
                (user,),
            )
            stats["goals"] = cur.fetchone()["c"]
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM erg_workouts
                WHERE username = %s AND workout_date >= DATE_SUB(CURDATE(), INTERVAL 7 DAY)
                """,
                (user,),
            )
            stats["workouts_week"] = cur.fetchone()["c"]
            cur.execute(
                """
                SELECT COALESCE(SUM(duration_seconds), 0) / 60.0 AS steady_min
                FROM erg_workouts
                WHERE username = %s
                  AND workout_date >= DATE_SUB(CURDATE(), INTERVAL 7 DAY)
                  AND duration_seconds > %s
                """,
                (user, pacing.STEADY_STATE_MIN_DURATION_SECONDS),
            )
            row = cur.fetchone()
            if row and row["steady_min"] is not None:
                stats["steady_minutes_week"] = int(round(float(row["steady_min"])))

            cur.execute(
                """
                SELECT id, title, target_seconds, target_date
                FROM erg_goals
                WHERE username = %s AND is_completed = 0
                ORDER BY target_date ASC
                LIMIT 1
                """,
                (user,),
            )
            primary_goal = cur.fetchone()
            if primary_goal:
                td = primary_goal.get("target_date")
                days_left = (td - date.today()).days if td else None
                primary_goal["days_left"] = days_left

            cur.execute(
                """
                SELECT id, workout_date, avg_split_seconds, label, workout_key,
                       duration_seconds, distance_meters, machine, entry_status
                FROM erg_workouts WHERE username = %s
                ORDER BY workout_date DESC, id DESC LIMIT 12
                """,
                (user,),
            )
            recent_workouts = cur.fetchall()
            cur.close()

            if primary_goal and predictions_enabled and primary_goal.get("target_seconds") is not None:
                current_2k_source = "profile"
                goal_plan = pacing.build_goal_plan(
                    chart,
                    float(primary_goal["target_seconds"]),
                    profile_two_k,
                    primary_goal.get("days_left"),
                )
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1146:
                raise
            flash(TRACKER_TABLES_MSG, "error")
        finally:
            conn.close()

    celebrate = session.pop("celebrate", None)
    break_card = None
    card_conn = get_db_connection()
    if card_conn is not None:
        try:
            import competition as competition_mod

            world = competition_mod.load_world(card_conn)
            linked = competition_mod.roster_for_user(world, user)
            scope = competition_mod.scope_choice(request.args.get("scope"), world["board"]["phase"])
            detail = (
                competition_mod.detail_for(world, int(linked["id"]), scope) if linked else None
            )
            break_card = {
                "board": world["board"],
                "scope": scope,
                "detail": detail,
                "linked": linked is not None,
            }
        except mysql.connector.Error as err:
            print(f"Break card error: {err}")
        finally:
            card_conn.close()
    return render_template(
        "dashboard.html",
        email=user,
        break_card=break_card,
        workout_types=workout_types,
        stats=stats,
        recent_workouts=recent_workouts,
        primary_goal=primary_goal,
        goal_plan=goal_plan,
        current_2k_source=current_2k_source,
        predictions_enabled=predictions_enabled,
        is_coxswain=is_coxswain,
        celebrate=celebrate,
        format_split=pacing.format_split,
    )


@login_required
@app.route("/goals")
def goals_list():
    user = session["user"]
    rows = []
    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor(dictionary=True)
            _GOALS_QUERY = """
                SELECT id, title, target_seconds, target_date, is_public, created_at, is_completed
                FROM erg_goals WHERE username = %s ORDER BY is_completed ASC, target_date ASC
            """
            try:
                cur.execute(_GOALS_QUERY, (user,))
            except mysql.connector.Error as col_err:
                if getattr(col_err, "errno", None) == 1054:
                    _ensure_goal_completion_column(conn)
                    cur.execute(_GOALS_QUERY, (user,))
                else:
                    raise
            rows = cur.fetchall()
            cur.close()
            today = date_class.today()
            for row in rows:
                td = row.get("target_date")
                row["days_left"] = (td - today).days if td else None
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1146:
                raise
            flash(TRACKER_TABLES_MSG, "error")
        finally:
            conn.close()
    chart = pacing.load_chart()
    pacing_chart = pacing.build_chart_table(chart)
    goal_targets = [
        float(g["target_seconds"])
        for g in rows
        if g.get("target_seconds") is not None and not g.get("is_completed")
    ]
    goal_plans: dict[int, dict] = {}
    predictions_enabled = False
    is_coxswain = False
    profile_two_k = None
    conn2 = get_db_connection()
    if conn2:
        try:
            _ensure_user_profile_columns(conn2)
            cur = conn2.cursor(dictionary=True)
            cur.execute(
                "SELECT two_k_seconds, six_k_seconds, is_coxswain FROM rowing_users WHERE username = %s",
                (user,),
            )
            prow = cur.fetchone()
            predictions_enabled = pacing.profile_supports_predictions(prow)
            is_coxswain = bool(prow and prow.get("is_coxswain"))
            if predictions_enabled and prow.get("two_k_seconds") is not None:
                profile_two_k = float(prow["two_k_seconds"])
            cur.close()
        except mysql.connector.Error:
            pass
        finally:
            conn2.close()

    today = date_class.today()
    if predictions_enabled and profile_two_k is not None:
        for g in rows:
            if g.get("is_completed") or g.get("target_seconds") is None:
                continue
            td = g.get("target_date")
            days_left = (td - today).days if td else None
            goal_plans[g["id"]] = pacing.build_goal_plan(
                chart, float(g["target_seconds"]), profile_two_k, days_left
            )

    return render_template(
        "goals.html",
        goals=rows,
        goal_plans=goal_plans,
        current_2k_source="profile" if predictions_enabled else None,
        predictions_enabled=predictions_enabled,
        is_coxswain=is_coxswain,
        format_split=pacing.format_split,
        today=today,
        pacing_chart=pacing_chart,
        goal_targets=goal_targets,
        chart_row_matches_goal=pacing.chart_row_matches_goal,
    )


@login_required
@app.route("/goals/new", methods=["GET", "POST"])
def goal_new():
    user = session["user"]
    if request.method == "POST":
        title = (request.form.get("title") or "").strip() or None
        raw_goal = request.form.get("target_2k", "")

        try:
            target_seconds = pacing.parse_goal_2k(raw_goal)
        except ValueError:
            flash("Enter a valid 2k goal time (for example 6:15.0).", "error")
            return render_template("goal_new.html", today_iso=date.today().isoformat()), 400

        target_date = request.form.get("target_date") or ""
        if not target_date:
            flash("Choose a target date for your goal.", "error")
            return render_template("goal_new.html", today_iso=date.today().isoformat()), 400

        is_public = 0

        conn = get_db_connection()
        if conn is None:
            flash("Database unavailable.", "error")
            return render_template("goal_new.html", today_iso=date.today().isoformat()), 503

        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO erg_goals (username, title, goal_kind, target_seconds, target_date, is_public)
                VALUES (%s, %s, 'time_2k', %s, %s, %s)
                """,
                (user, title, target_seconds, target_date, is_public),
            )
            conn.commit()
            cur.close()
        except mysql.connector.Error as err:
            conn.rollback()
            if getattr(err, "errno", None) == 1146:
                flash(TRACKER_TABLES_MSG, "error")
            else:
                print(f"Goal save error: {err}")
                flash("Could not save your goal.", "error")
            return render_template("goal_new.html", today_iso=date.today().isoformat()), 500
        finally:
            conn.close()

        session["celebrate"] = "goal_created"
        flash("Goal set! Time to get to work.", "success")
        return redirect(url_for("goals_list"))

    return render_template("goal_new.html", today_iso=date.today().isoformat())


@login_required
@app.route("/workouts")
def workouts_list():
    user = session["user"]
    rows = []
    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor(dictionary=True)
            import competition as competition_mod

            competition_mod.ensure_schema(conn)
            cur.execute(
                """
                SELECT w.id, w.workout_date, w.label, w.avg_split_seconds, w.pace_rating,
                       w.expected_split_seconds, w.split_delta_seconds, w.workout_key,
                       w.duration_seconds, w.distance_meters, w.machine, w.entry_status,
                       w.break_workout_key,
                       g.title AS goal_title
                FROM erg_workouts w
                LEFT JOIN erg_goals g ON w.goal_id = g.id
                WHERE w.username = %s
                ORDER BY w.workout_date DESC, w.id DESC
                """,
                (user,),
            )
            rows = cur.fetchall()
            cur.close()
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1146:
                raise
            flash(TRACKER_TABLES_MSG, "error")
        finally:
            conn.close()

    today = date.today()
    cal_y, cal_m, cal_first, cal_last = _calendar_month_bounds(request, today)
    cal_events = _workout_calendar_events_for_month(user, cal_first, cal_last)

    chart = pacing.load_chart()
    return render_template(
        "workouts.html",
        workouts=rows,
        workout_types=chart.get("workout_types", {}),
        format_split=pacing.format_split,
        events_json=json.dumps(cal_events),
        cal_year=cal_y,
        cal_month=cal_m,
        cal_date_iso=cal_first.isoformat(),
    )


@login_required
@app.route("/workouts/new", methods=["GET", "POST"])
def workout_new():
    user = session["user"]
    gate = get_db_connection()
    if gate is not None:
        try:
            import competition as competition_mod

            blocked = competition_mod.logging_block_message(gate, user)
            if blocked:
                flash(blocked, "error")
                return redirect(url_for("dashboard"))
        except mysql.connector.Error as err:
            print(f"Workout gate error: {err}")
        finally:
            gate.close()
    chart = pacing.load_chart()
    workout_types = chart.get("workout_types", {})
    default_key = chart.get("default_steady_workout_key", "split_offset_plus_18")

    goals = []
    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor(dictionary=True)
            cur.execute(
                """
                SELECT id, title, target_seconds, target_date
                FROM erg_goals WHERE username = %s ORDER BY target_date ASC
                """,
                (user,),
            )
            goals = cur.fetchall()
            cur.close()
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1146:
                raise
            flash(TRACKER_TABLES_MSG, "error")
        finally:
            conn.close()

    if request.method == "POST":
        if not goals:
            flash("Create a goal first so we can compare your splits to the pacing chart.", "error")
            return redirect(url_for("goal_new"))

        goal_id = request.form.get("goal_id") or ""
        try:
            gid = int(goal_id)
        except ValueError:
            gid = 0

        try:
            actual_split = pacing.parse_split(request.form.get("avg_split", ""))
        except ValueError:
            flash("Enter your average split like 2:05.5 (pace per 500m).", "error")
            return (
                render_template(
                    "workout_new.html",
                    goals=goals,
                    workout_types=workout_types,
                    default_key=default_key,
                    today_iso=date.today().isoformat(),
                ),
                400,
            )

        wk_key = request.form.get("workout_key") or default_key
        if wk_key not in workout_types:
            wk_key = default_key

        workout_date = request.form.get("workout_date") or date.today().isoformat()
        label = (request.form.get("label") or "").strip() or None
        notes = (request.form.get("notes") or "").strip() or None

        dur_raw = (request.form.get("duration_seconds") or "").strip()
        duration_seconds = int(dur_raw) if dur_raw.isdigit() else None

        dist_raw = (request.form.get("distance_meters") or "").strip()
        distance_meters = int(dist_raw) if dist_raw.isdigit() else None

        effective_dur = pacing.effective_workout_duration(
            duration_seconds, distance_meters, actual_split
        )
        if duration_seconds is None and effective_dur is not None:
            duration_seconds = effective_dur

        conn = get_db_connection()
        if conn is None:
            flash("Database unavailable.", "error")
            return render_template(
                "workout_new.html",
                goals=goals,
                workout_types=workout_types,
                default_key=default_key,
                today_iso=date.today().isoformat(),
            ), 503

        cur = None
        try:
            cur = conn.cursor(dictionary=True)
            cur.execute(
                "SELECT id, target_seconds FROM erg_goals WHERE id = %s AND username = %s",
                (gid, user),
            )
            g_row = cur.fetchone()
            if not g_row:
                flash("Pick one of your goals.", "error")
                return (
                    render_template(
                        "workout_new.html",
                        goals=goals,
                        workout_types=workout_types,
                        default_key=default_key,
                        today_iso=date.today().isoformat(),
                    ),
                    400,
                )

            is_steady = pacing.is_steady_state_workout(effective_dur)
            expected = None
            if not is_steady:
                expected = pacing.expected_split_for_workout(
                    chart, float(g_row["target_seconds"]), wk_key
                )
                if expected is None:
                    flash("Could not compute an expected split from the pacing chart.", "error")
                    return (
                        render_template(
                            "workout_new.html",
                            goals=goals,
                            workout_types=workout_types,
                            default_key=default_key,
                            today_iso=date.today().isoformat(),
                        ),
                        500,
                    )

            rating, expected, delta = pacing.workout_scoring_fields(
                actual_split, expected, duration_seconds, distance_meters
            )

            import competition as competition_mod
            import competition_routes

            competition_mod.ensure_schema(conn)
            try:
                extra = competition_routes.prepare_logged_workout(user, request.form, request.files)
            except ValueError as err:
                flash(str(err), "error")
                return (
                    render_template(
                        "workout_new.html",
                        goals=goals,
                        workout_types=workout_types,
                        default_key=default_key,
                        today_iso=date.today().isoformat(),
                    ),
                    400,
                )
            identity = extra["break_workout_key"] or wk_key
            try:
                session_day = date.fromisoformat(str(workout_date)[:10])
            except ValueError:
                session_day = date.today()
            duplicate_id = competition_mod.find_duplicate(
                conn, user, session_day, identity, distance_meters
            )
            if duplicate_id:
                flash(
                    "That session is already logged for this date, workout, and meters. "
                    "Rejected entries do not block a new one.",
                    "error",
                )
                return (
                    render_template(
                        "workout_new.html",
                        goals=goals,
                        workout_types=workout_types,
                        default_key=default_key,
                        today_iso=date.today().isoformat(),
                    ),
                    409,
                )

            cur.execute(
                """
                INSERT INTO erg_workouts (
                    username, goal_id, workout_date, label, duration_seconds, distance_meters,
                    avg_split_seconds, workout_key, pace_rating, expected_split_seconds,
                    split_delta_seconds, notes, machine, entry_status, interval_splits,
                    logbook_url, evidence_path, break_workout_key, created_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    user,
                    gid,
                    workout_date,
                    label,
                    duration_seconds,
                    distance_meters,
                    actual_split,
                    wk_key,
                    rating,
                    expected,
                    delta,
                    notes,
                    extra["machine"],
                    extra["entry_status"],
                    extra["interval_splits"],
                    extra["logbook_url"],
                    extra["evidence_path"],
                    extra["break_workout_key"],
                    extra["created_at"],
                ),
            )
            conn.commit()
            _update_streak(conn, user, workout_date)
            if extra["machine"] != "rower":
                machine_name = "SkiErg" if extra["machine"] == "skierg" else "BikeErg"
                flash(
                    f"Saved. {machine_name} sessions are kept and do not count toward meters, progress, or goals.",
                    "info",
                )
                return redirect(url_for("dashboard"))
            if is_steady:
                flash(
                    f"Steady workout logged — {format_minutes(effective_dur / 60.0)} "
                    "toward your weekly target.",
                    "success",
                )
            else:
                if delta is not None and delta <= 0:
                    session["celebrate"] = "perfect_workout"
                flash(
                    f"Workout logged — target split {pacing.format_split(expected)} "
                    f"({delta:+.1f}s vs chart).",
                    "success",
                )
            return redirect(url_for("dashboard"))
        except mysql.connector.Error as err:
            conn.rollback()
            if getattr(err, "errno", None) == 1146:
                flash(TRACKER_TABLES_MSG, "error")
            else:
                print(f"Workout save error: {err}")
                flash("Could not save workout.", "error")
            return (
                render_template(
                    "workout_new.html",
                    goals=goals,
                    workout_types=workout_types,
                    default_key=default_key,
                    today_iso=date.today().isoformat(),
                ),
                500,
            )
        finally:
            if cur is not None:
                cur.close()
            conn.close()

    return render_template(
        "workout_new.html",
        goals=goals,
        workout_types=workout_types,
        default_key=default_key,
        today_iso=date.today().isoformat(),
    )


@login_required
@app.route("/goals/<int:goal_id>/edit", methods=["GET", "POST"])
def goal_edit(goal_id):
    user = session["user"]
    conn = get_db_connection()
    if conn is None:
        flash("Database unavailable.", "error")
        return redirect(url_for("goals_list"))

    goal = None
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT id, title, target_seconds, target_date, is_public FROM erg_goals WHERE id = %s AND username = %s",
            (goal_id, user),
        )
        goal = cur.fetchone()
        cur.close()
    except mysql.connector.Error as err:
        if getattr(err, "errno", None) != 1146:
            raise
        flash(TRACKER_TABLES_MSG, "error")
    finally:
        conn.close()

    if not goal:
        flash("Goal not found.", "error")
        return redirect(url_for("goals_list"))

    if request.method == "POST":
        title = (request.form.get("title") or "").strip() or None
        raw_goal = request.form.get("target_2k", "")

        try:
            target_seconds = pacing.parse_goal_2k(raw_goal)
        except ValueError:
            flash("Enter a valid 2k goal time (for example 6:15.0).", "error")
            return render_template(
                "goal_edit.html", goal=goal, today_iso=date.today().isoformat(),
                format_split=pacing.format_split,
            ), 400

        target_date = request.form.get("target_date") or ""
        if not target_date:
            flash("Choose a target date.", "error")
            return render_template(
                "goal_edit.html", goal=goal, today_iso=date.today().isoformat(),
                format_split=pacing.format_split,
            ), 400

        is_public = 0

        conn2 = get_db_connection()
        if conn2 is None:
            flash("Database unavailable.", "error")
            return render_template(
                "goal_edit.html", goal=goal, today_iso=date.today().isoformat(),
                format_split=pacing.format_split,
            ), 503

        try:
            cur = conn2.cursor()
            cur.execute(
                """
                UPDATE erg_goals
                SET title=%s, target_seconds=%s, target_date=%s, is_public=%s
                WHERE id=%s AND username=%s
                """,
                (title, target_seconds, target_date, is_public, goal_id, user),
            )
            conn2.commit()
            cur.close()
            flash("Goal updated.", "success")
            return redirect(url_for("goals_list"))
        except mysql.connector.Error as err:
            conn2.rollback()
            print(f"Goal edit error: {err}")
            flash("Could not update goal.", "error")
            return render_template(
                "goal_edit.html", goal=goal, today_iso=date.today().isoformat(),
                format_split=pacing.format_split,
            ), 500
        finally:
            conn2.close()

    return render_template(
        "goal_edit.html",
        goal=goal,
        today_iso=date.today().isoformat(),
        format_split=pacing.format_split,
    )


@login_required
@app.route("/goals/<int:goal_id>/complete", methods=["POST"])
def goal_complete(goal_id):
    user = session["user"]
    conn = get_db_connection()
    if conn is None:
        flash("Database unavailable.", "error")
        return redirect(url_for("goals_list"))

    try:
        cur = conn.cursor()
        try:
            cur.execute(
                "UPDATE erg_goals SET is_completed = 1 WHERE id = %s AND username = %s",
                (goal_id, user),
            )
        except mysql.connector.Error as col_err:
            if getattr(col_err, "errno", None) == 1054:
                _ensure_goal_completion_column(conn)
                cur.execute(
                    "UPDATE erg_goals SET is_completed = 1 WHERE id = %s AND username = %s",
                    (goal_id, user),
                )
            else:
                raise
        conn.commit()
        cur.close()
        session["celebrate"] = "goal_completed"
        flash("Goal completed! Incredible work — you crushed it.", "success")
    except mysql.connector.Error as err:
        conn.rollback()
        print(f"Goal complete error: {err}")
        flash("Could not mark goal as complete.", "error")
    finally:
        conn.close()

    return redirect(url_for("goals_list"))


@login_required
@app.route("/profile", methods=["GET", "POST"])
def profile():
    user = session["user"]
    current_phone = ""
    current_two_k = ""
    current_six_k = ""
    is_coxswain = False
    predictions_enabled = False
    conn = get_db_connection()
    if conn is None:
        flash("Database unavailable.", "error")
        return render_template(
            "profile.html",
            current_phone=current_phone,
            current_two_k=current_two_k,
            current_six_k=current_six_k,
            is_coxswain=is_coxswain,
            predictions_enabled=predictions_enabled,
            scan_state=_private_scan_state(None),
            scan_week_choices=(1, 2, 4, 8, 12),
        )

    if request.method == "POST":
        phone_raw = (request.form.get("whatsapp_phone") or "").strip()
        phone_norm = re.sub(r"\D", "", phone_raw) or None
        is_coxswain_raw = (request.form.get("is_coxswain") or "").strip()
        if is_coxswain_raw not in ("0", "1"):
            flash("Please indicate whether you are a coxswain.", "error")
            return redirect(url_for("profile"))
        is_coxswain = is_coxswain_raw == "1"
        no_erg_times = request.form.get("no_erg_times") == "1"

        two_k_seconds = None
        six_k_seconds = None
        if is_coxswain or no_erg_times:
            if (request.form.get("two_k") or "").strip() or (request.form.get("six_k") or "").strip():
                flash("Leave 2k and 6k blank when you are a coxswain or don't have test times yet.", "error")
                return redirect(url_for("profile"))
        else:
            two_k_raw = (request.form.get("two_k") or "").strip()
            six_k_raw = (request.form.get("six_k") or "").strip()
            if not two_k_raw or not six_k_raw:
                flash("Enter both your current 2k and 6k times, or check that you don't have them yet.", "error")
                return redirect(url_for("profile"))
            two_k_seconds, err = _parse_optional_erg_time(two_k_raw, "2k")
            if err:
                flash(err, "error")
                return redirect(url_for("profile"))
            six_k_seconds, err = _parse_optional_erg_time(six_k_raw, "6k")
            if err:
                flash(err, "error")
                return redirect(url_for("profile"))
        try:
            _ensure_whatsapp_phone_column(conn)
            _ensure_user_profile_columns(conn)
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE rowing_users
                SET whatsapp_phone = %s, two_k_seconds = %s, six_k_seconds = %s, is_coxswain = %s
                WHERE username = %s
                """,
                (phone_norm, two_k_seconds, six_k_seconds, 1 if is_coxswain else 0, user),
            )
            conn.commit()
            cur.close()
            linked = 0
            if phone_norm:
                try:
                    linked = ocr_processor.link_unmatched_scans(phone_norm)
                except mysql.connector.Error as link_err:
                    print(f"Scan link error: {link_err}")
            if linked:
                flash(
                    f"Profile updated. Linked {linked} earlier scan{'s' if linked != 1 else ''} to your account.",
                    "success",
                )
            else:
                flash("Profile updated.", "success")
        except mysql.connector.Error as err:
            conn.rollback()
            print(f"Profile update error: {err}")
            flash("Could not update profile.", "error")
        finally:
            conn.close()
        return redirect(url_for("profile"))

    scan_state = _private_scan_state(None)
    try:
        _ensure_whatsapp_phone_column(conn)
        _ensure_user_profile_columns(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT whatsapp_phone, two_k_seconds, six_k_seconds, is_coxswain FROM rowing_users WHERE username = %s",
            (user,),
        )
        row = cur.fetchone()
        if row:
            if row.get("whatsapp_phone"):
                current_phone = row["whatsapp_phone"]
            if row.get("two_k_seconds") is not None:
                current_two_k = pacing.format_split(float(row["two_k_seconds"]))
            if row.get("six_k_seconds") is not None:
                current_six_k = pacing.format_split(float(row["six_k_seconds"]))
            is_coxswain = bool(row.get("is_coxswain"))
            predictions_enabled = pacing.profile_supports_predictions(row)
        cur.close()
        scan_state = _load_private_scan_state(conn, user)
    except mysql.connector.Error as err:
        print(f"Profile load error: {err}")
    finally:
        conn.close()

    return render_template(
        "profile.html",
        current_phone=current_phone,
        current_two_k=current_two_k,
        current_six_k=current_six_k,
        is_coxswain=is_coxswain,
        predictions_enabled=predictions_enabled,
        scan_state=scan_state,
        scan_week_choices=(1, 2, 4, 8, 12),
    )


@login_required
@app.route("/profile/private-scan", methods=["POST"])
def profile_private_scan():
    """Queue a WhatsApp import of this athlete's images only."""
    user = session["user"]
    try:
        weeks = int(request.form.get("weeks") or "0")
    except ValueError:
        weeks = 0
    if weeks not in (1, 2, 4, 8, 12):
        flash("Choose how many weeks to scan.", "error")
        return redirect(url_for("profile"))

    conn = get_db_connection()
    if conn is None:
        flash("Database unavailable.", "error")
        return redirect(url_for("profile"))
    try:
        phone = _user_whatsapp_phone(conn, user)
        digits = re.sub(r"\D", "", phone or "")
        if len(digits) < 10:
            flash("Save your WhatsApp number before scanning.", "error")
            return redirect(url_for("profile"))
        current = _latest_private_scan(conn, user)
        age = int(current.get("age_seconds") or 0) if current else 0
        if (
            current
            and current.get("status") in ("queued", "running")
            and age < _PRIVATE_SCAN_ACTIVE_SECONDS
        ):
            _wake_private_scan()
            if current.get("status") == "running":
                flash("Your scan is already running. This page updates as it goes.", "info")
            else:
                flash("Your scan is already queued. The scraper was just told to start it.", "info")
            return redirect(url_for("profile"))
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO private_scan_requests (username, phone, weeks, status)
            VALUES (%s, %s, %s, 'queued')
            """,
            (user, digits, weeks),
        )
        conn.commit()
        cur.close()
        _wake_private_scan()
        span = "week" if weeks == 1 else "weeks"
        if _whatsapp_link_status().get("connected"):
            flash(
                f"Scan started for the last {weeks} {span}. It is picking up your messages now.",
                "success",
            )
        else:
            flash(
                f"Scan saved for the last {weeks} {span}. "
                "WhatsApp is not connected, so it will start as soon as the scraper is back.",
                "info",
            )
    except mysql.connector.Error as err:
        conn.rollback()
        print(f"Private scan queue error: {err}")
        flash("Could not queue the scan.", "error")
    finally:
        conn.close()
    return redirect(url_for("profile"))


@login_required
@app.route("/profile/private-scan/status")
def profile_private_scan_status():
    """Live status for the signed-in athlete's latest personal scan."""
    user = session["user"]
    conn = get_db_connection()
    if conn is None:
        state = _private_scan_state(None)
        state["detail"] = "Database unavailable."
        return jsonify(state), 503
    try:
        state = _load_private_scan_state(conn, user)
    except mysql.connector.Error as err:
        print(f"Private scan status error: {err}")
        state = _private_scan_state(None)
        state["detail"] = "Could not read the scan status."
        return jsonify(state), 500
    finally:
        conn.close()
    return jsonify(state)


def _row_workout_date_as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


_WORKOUT_CAL_TIER_COLORS = {
    5: ("#22c55e", "#0f172a", "#16a34a"),
    4: ("#84cc16", "#1a2e05", "#65a30d"),
    3: ("#eab308", "#1c1917", "#ca8a04"),
    2: ("#f97316", "#1c1917", "#ea580c"),
    1: ("#ef4444", "#fff5f5", "#dc2626"),
}


def _calendar_month_bounds(req, today: date) -> tuple[int, int, date, date]:
    y = req.args.get("year", type=int) or today.year
    m = req.args.get("month", type=int) or today.month
    if m < 1 or m > 12 or y < 1990 or y > 2105:
        y, m = today.year, today.month
    try:
        first = date(y, m, 1)
    except ValueError:
        y, m = today.year, today.month
        first = date(y, m, 1)
    if m == 12:
        last = date(y, 12, 31)
    else:
        last = date(y, m + 1, 1) - timedelta(days=1)
    return y, m, first, last


def _workout_calendar_events_for_month(user: str, first: date, last: date) -> list[dict]:
    day_stats: dict[date, dict] = {}
    conn = get_db_connection()
    if conn is None:
        flash("Unable to reach the database.", "error")
        return []
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            SELECT workout_date,
                   COUNT(*) AS n,
                   COALESCE(SUM(duration_seconds), 0) / 60.0 AS total_min
            FROM erg_workouts
            WHERE username = %s AND workout_date >= %s AND workout_date <= %s
            GROUP BY workout_date
            """,
            (user, first, last),
        )
        for row in cur.fetchall():
            dkey = _row_workout_date_as_date(row["workout_date"])
            day_stats[dkey] = {
                "count": int(row["n"]),
                "minutes": float(row["total_min"] or 0),
            }
        cur.close()
    except mysql.connector.Error as err:
        if getattr(err, "errno", None) != 1146:
            raise
        flash(TRACKER_TABLES_MSG, "error")
        return []
    finally:
        conn.close()

    events = []
    for d, info in day_stats.items():
        n = info["count"]
        mins = info["minutes"]
        title = f"{n} workout{'s' if n != 1 else ''}"
        if mins >= 1:
            title += f" · {format_minutes(mins)}"
        bg, txt, border = _WORKOUT_CAL_TIER_COLORS.get(4, _WORKOUT_CAL_TIER_COLORS[4])
        events.append({
            "id": f"workout-{d.isoformat()}",
            "title": title,
            "start": d.isoformat(),
            "allDay": True,
            "backgroundColor": bg,
            "borderColor": border,
            "textColor": txt,
        })
    return events


@login_required
@app.route("/calendar")
def workout_calendar():
    q = {k: request.args[k] for k in ("year", "month") if k in request.args}
    return redirect(url_for("workouts_list", **q))


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("login"))


# ── My WhatsApp scans ─────────────────────────────────────────────────────────


def _user_whatsapp_phone(conn, username: str) -> str | None:
    _ensure_whatsapp_phone_column(conn)
    cur = conn.cursor(dictionary=True)
    cur.execute(
        "SELECT whatsapp_phone FROM rowing_users WHERE username = %s",
        (username,),
    )
    row = cur.fetchone()
    cur.close()
    phone = row.get("whatsapp_phone") if row else None
    return phone or None


def _load_user_scan(conn, username: str, scan_id: int) -> tuple[dict | None, dict | None]:
    """Return (scan row, linked workout row) if the athlete may access this scan."""
    phone = _user_whatsapp_phone(conn, username)
    cur = conn.cursor(dictionary=True)
    cur.execute("SELECT * FROM pending_whatsapp_scans WHERE id = %s", (scan_id,))
    scan = cur.fetchone()
    workout = None
    if scan and scan.get("workout_id"):
        cur.execute(
            """
            SELECT id, username, goal_id, workout_date, label, duration_seconds,
                   distance_meters, avg_split_seconds, workout_key, pace_rating,
                   expected_split_seconds, split_delta_seconds
            FROM erg_workouts WHERE id = %s
            """,
            (scan["workout_id"],),
        )
        workout = cur.fetchone()
    cur.close()

    if not scan or scan.get("status") == "rejected":
        return None, None
    if not ocr_processor.scan_belongs_to_user(
        scan,
        username,
        phone,
        workout.get("username") if workout else None,
    ):
        return None, None
    return scan, workout


@login_required
@app.route("/my-scans")
def my_scans_list():
    user = session["user"]
    rows: list = []
    scan_state = _private_scan_state(None)
    conn = get_db_connection()
    if conn is None:
        flash("Unable to reach the database.", "error")
    else:
        try:
            scan_state = _load_private_scan_state(conn, user)
            phone = _user_whatsapp_phone(conn, user)
            sender_norm = ocr_processor.normalize_phone(phone)
            cur = conn.cursor(dictionary=True)
            cur.execute(
                """
                SELECT s.id, s.image_path, s.received_at, s.status, s.sender_phone,
                       s.detected_split_seconds, s.detected_distance_meters, s.workout_id,
                       w.workout_date, w.avg_split_seconds AS logged_split,
                       w.distance_meters AS logged_distance, w.duration_seconds AS logged_duration,
                       w.workout_key, w.label AS workout_label,
                       g.title AS goal_title
                FROM pending_whatsapp_scans s
                LEFT JOIN erg_workouts w ON w.id = s.workout_id AND w.username = %s
                LEFT JOIN erg_goals g ON g.id = w.goal_id
                WHERE s.status != 'rejected'
                  AND (
                    s.matched_username = %s
                    OR w.id IS NOT NULL
                    OR (
                      %s != ''
                      AND (
                        REGEXP_REPLACE(s.sender_phone, '[^0-9]', '') = %s
                        OR (
                          CHAR_LENGTH(%s) >= 10
                          AND CHAR_LENGTH(REGEXP_REPLACE(s.sender_phone, '[^0-9]', '')) >= 10
                          AND RIGHT(REGEXP_REPLACE(s.sender_phone, '[^0-9]', ''), 10) = RIGHT(%s, 10)
                        )
                      )
                    )
                  )
                ORDER BY s.received_at DESC
                LIMIT 80
                """,
                (user, user, sender_norm, sender_norm, sender_norm, sender_norm),
            )
            rows = cur.fetchall()
            cur.close()
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) == 1146:
                flash("WhatsApp scan tables are missing. Apply wa_schema.sql to your database.", "error")
            else:
                raise
        finally:
            conn.close()

    return render_template(
        "my_scans.html",
        scans=rows,
        scan_state=scan_state,
        format_split=pacing.format_split,
        format_minutes=format_minutes,
        is_steady_workout=pacing.is_steady_state_workout,
        effective_workout_duration=pacing.effective_workout_duration,
    )


@login_required
@app.route("/my-scans/<int:scan_id>/image")
def my_scan_image(scan_id):
    user = session["user"]
    conn = get_db_connection()
    if conn is None:
        return "Database unavailable", 503
    try:
        scan, _ = _load_user_scan(conn, user, scan_id)
    finally:
        conn.close()
    if not scan:
        return "Not found", 404
    image_path = scan.get("image_path")
    if not image_path or not Path(image_path).exists():
        return "Image not found", 404
    return send_file(image_path)


@login_required
@app.route("/my-scans/<int:scan_id>", methods=["GET", "POST"])
def my_scan_detail(scan_id):
    user = session["user"]
    chart = pacing.load_chart()
    workout_types = chart.get("workout_types", {})
    default_key = chart.get("default_steady_workout_key", "split_offset_plus_18")

    conn = get_db_connection()
    if conn is None:
        flash("Database unavailable.", "error")
        return redirect(url_for("my_scans_list"))

    scan, workout = _load_user_scan(conn, user, scan_id)
    if not scan:
        conn.close()
        flash("Scan not found or not linked to your account.", "error")
        return redirect(url_for("my_scans_list"))

    goals: list = []
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            SELECT id, title, target_seconds, target_date
            FROM erg_goals WHERE username = %s AND is_completed = 0
            ORDER BY target_date ASC
            """,
            (user,),
        )
        goals = cur.fetchall()
        cur.close()
    except mysql.connector.Error:
        pass

    if request.method == "POST":
        split_raw = (request.form.get("avg_split") or "").strip()
        workout_key = (request.form.get("workout_key") or "").strip()
        goal_id_raw = (request.form.get("goal_id") or "").strip()
        workout_date = request.form.get("workout_date") or date.today().isoformat()
        dist_raw = (request.form.get("distance_meters") or "").strip()
        dur_raw = (request.form.get("duration_seconds") or "").strip()
        label = (request.form.get("label") or "").strip() or None
        if not goal_id_raw and workout and workout.get("goal_id"):
            goal_id_raw = str(workout["goal_id"])
        log_workout = bool(goal_id_raw)

        try:
            split_seconds = pacing.parse_split(split_raw)
        except ValueError:
            flash("Enter a valid split like 1:58.5.", "error")
            return redirect(url_for("my_scan_detail", scan_id=scan_id))

        distance_meters = int(dist_raw) if dist_raw.isdigit() else None
        duration_seconds = int(dur_raw) if dur_raw.isdigit() else None

        if workout_key and workout_key not in workout_types and not re.fullmatch(r"[A-Za-z0-9:./_-]{1,64}", workout_key):
            workout_key = ""

        try:
            cur = conn.cursor()
            ocr_processor.ensure_scan_reading_columns(cur, conn)
            cur.execute(
                """
                UPDATE pending_whatsapp_scans
                SET detected_split_seconds = %s, detected_distance_meters = %s,
                    detected_duration_seconds = %s, detected_piece_label = %s,
                    detected_workout_key = %s
                WHERE id = %s
                """,
                (
                    split_seconds,
                    distance_meters,
                    duration_seconds,
                    label,
                    workout_key or None,
                    scan_id,
                ),
            )
            conn.commit()
            cur.close()
        except mysql.connector.Error:
            conn.rollback()
            flash("Could not update scan values.", "error")
            conn.close()
            return redirect(url_for("my_scan_detail", scan_id=scan_id))

        if log_workout or workout:
            if not goal_id_raw:
                flash("Choose a goal to log or update this workout.", "error")
                conn.close()
                return redirect(url_for("my_scan_detail", scan_id=scan_id))
            try:
                goal_id = int(goal_id_raw)
            except ValueError:
                flash("Choose a valid goal.", "error")
                conn.close()
                return redirect(url_for("my_scan_detail", scan_id=scan_id))

            result = ocr_processor.save_scan_workout(
                scan_id,
                user,
                split_seconds,
                workout_key,
                goal_id,
                workout_date,
                distance_meters=distance_meters,
                duration_seconds=duration_seconds,
                label=label,
            )
            if not result.get("error"):
                _update_streak(conn, user, workout_date)
            conn.close()
            if result.get("error"):
                flash(f"Could not save workout: {result['error']}", "error")
                return redirect(url_for("my_scan_detail", scan_id=scan_id))

            if result.get("steady"):
                flash(
                    f"Workout updated — {format_minutes((result.get('duration_seconds') or 0) / 60.0)} "
                    "steady volume logged.",
                    "success",
                )
            elif result.get("expected") is not None:
                flash(
                    f"Workout updated — target split {pacing.format_split(result['expected'])}.",
                    "success",
                )
            else:
                flash("Workout saved.", "success")
            return redirect(url_for("my_scan_detail", scan_id=scan_id))

        conn.close()
        flash("Scan values updated. Choose a goal and save again to log as a workout.", "success")
        return redirect(url_for("my_scan_detail", scan_id=scan_id))

    conn.close()

    form = {
        "avg_split": "",
        "distance_meters": "",
        "duration_seconds": "",
        "workout_key": "",
        "goal_id": "",
        "workout_date": date.today().isoformat(),
        "label": "",
    }
    if workout:
        form["avg_split"] = pacing.format_split(float(workout["avg_split_seconds"]))
        form["distance_meters"] = workout.get("distance_meters") or ""
        form["duration_seconds"] = workout.get("duration_seconds") or ""
        form["workout_key"] = workout.get("workout_key") or ""
        form["goal_id"] = workout.get("goal_id") or ""
        wd = workout.get("workout_date")
        form["workout_date"] = wd.isoformat() if hasattr(wd, "isoformat") else str(wd)[:10]
        form["label"] = workout.get("label") or ""
    else:
        if scan.get("detected_split_seconds") is not None:
            form["avg_split"] = pacing.format_split(float(scan["detected_split_seconds"]))
        form["distance_meters"] = scan.get("detected_distance_meters") or ""
        form["duration_seconds"] = scan.get("detected_duration_seconds") or ""
        form["workout_key"] = scan.get("detected_workout_key") or ""
        form["label"] = scan.get("detected_piece_label") or ""
        recv = scan.get("received_at")
        if recv:
            form["workout_date"] = recv.strftime("%Y-%m-%d") if hasattr(recv, "strftime") else str(recv)[:10]

    parsed_split = None
    if form["avg_split"]:
        try:
            parsed_split = pacing.parse_split(form["avg_split"])
        except ValueError:
            parsed_split = None
    dur_val = int(form["duration_seconds"]) if str(form["duration_seconds"]).isdigit() else None
    dist_val = int(form["distance_meters"]) if str(form["distance_meters"]).isdigit() else None
    effective_dur = (
        pacing.effective_workout_duration(dur_val, dist_val, parsed_split)
        if parsed_split is not None
        else None
    )

    return render_template(
        "my_scan_detail.html",
        scan=scan,
        workout=workout,
        goals=goals,
        form=form,
        workout_types=workout_types,
        default_key=default_key,
        effective_dur=effective_dur,
        format_split=pacing.format_split,
        format_minutes=format_minutes,
        is_steady_workout=pacing.is_steady_state_workout,
    )


# ── Coxswain team workspace ───────────────────────────────────────────────────


def _fetch_team_athletes(conn, week_start: date, week_end: date) -> list[dict]:
    """All rowers with weekly workout counts, verification backlog, and progress hints."""
    _ensure_user_profile_columns(conn)
    _ensure_workout_verification_columns(conn)
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """
        SELECT u.username, u.two_k_seconds, u.six_k_seconds, u.streak_count,
               g.id AS goal_id, g.title AS goal_title, g.target_seconds,
               g.target_date, g.is_completed AS goal_completed
        FROM rowing_users u
        LEFT JOIN erg_goals g ON g.id = (
            SELECT g2.id FROM erg_goals g2
            WHERE g2.username = u.username AND g2.is_completed = 0
            ORDER BY g2.target_date ASC
            LIMIT 1
        )
        WHERE u.is_coxswain = 0
        ORDER BY u.username
        """
    )
    athletes = cur.fetchall()
    today = date.today()
    thirty_ago = today - timedelta(days=30)

    for athlete in athletes:
        uname = athlete["username"]
        athlete["display_name"] = _display_name(uname)

        cur.execute(
            """
            SELECT COUNT(*) AS c FROM erg_workouts
            WHERE username = %s AND workout_date >= %s AND workout_date <= %s
            """,
            (uname, week_start, week_end),
        )
        athlete["workouts_week"] = int(cur.fetchone()["c"])
        athlete["meets_weekly_target"] = athlete["workouts_week"] >= COXSWAIN_WEEKLY_TARGET

        cur.execute(
            """
            SELECT COUNT(*) AS c FROM erg_workouts
            WHERE username = %s AND verified_at IS NULL
              AND workout_date >= %s
            """,
            (uname, thirty_ago),
        )
        athlete["unverified_count"] = int(cur.fetchone()["c"])

        cur.execute(
            """
            SELECT COALESCE(SUM(duration_seconds), 0) / 60.0 AS steady_min
            FROM erg_workouts
            WHERE username = %s
              AND workout_date >= %s AND workout_date <= %s
              AND duration_seconds > %s
            """,
            (uname, week_start, week_end, pacing.STEADY_STATE_MIN_DURATION_SECONDS),
        )
        steady_row = cur.fetchone()
        athlete["steady_minutes_week"] = int(round(float(steady_row["steady_min"] or 0)))

        cur.execute(
            """
            SELECT split_delta_seconds, pace_rating
            FROM erg_workouts
            WHERE username = %s AND workout_date >= %s
              AND (pace_rating IS NOT NULL OR split_delta_seconds IS NOT NULL)
            """,
            (uname, thirty_ago),
        )
        scores = []
        for wr in cur.fetchall():
            scores.append(
                pacing.workout_pace_score(
                    wr.get("split_delta_seconds"), wr.get("pace_rating")
                )
            )
        athlete["avg_pace_score_30d"] = (
            round(sum(scores) / len(scores), 2) if scores else None
        )

        cur.execute(
            """
            SELECT workout_date FROM erg_workouts
            WHERE username = %s ORDER BY workout_date DESC, id DESC LIMIT 1
            """,
            (uname,),
        )
        last_row = cur.fetchone()
        athlete["last_workout_date"] = last_row["workout_date"] if last_row else None

        td = athlete.get("target_date")
        athlete["goal_days_left"] = (td - today).days if td else None

        if (
            athlete.get("target_seconds") is not None
            and athlete.get("two_k_seconds") is not None
            and not athlete.get("goal_completed")
        ):
            athlete["gap_2k_seconds"] = float(athlete["two_k_seconds"]) - float(
                athlete["target_seconds"]
            )
        else:
            athlete["gap_2k_seconds"] = None

    cur.close()
    athletes.sort(
        key=lambda a: (
            not a["meets_weekly_target"],
            -(a["workouts_week"] or 0),
            a["display_name"].lower(),
        )
    )
    return athletes


def _fetch_athlete_workouts(conn, username: str, limit: int = 80) -> list[dict]:
    _ensure_workout_verification_columns(conn)
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """
        SELECT w.id, w.workout_date, w.label, w.avg_split_seconds, w.pace_rating,
               w.expected_split_seconds, w.split_delta_seconds, w.workout_key,
               w.duration_seconds, w.distance_meters, w.verified_at, w.verified_by,
               g.title AS goal_title
        FROM erg_workouts w
        LEFT JOIN erg_goals g ON w.goal_id = g.id
        WHERE w.username = %s
        ORDER BY w.workout_date DESC, w.id DESC
        LIMIT %s
        """,
        (username, limit),
    )
    rows = cur.fetchall()
    cur.close()
    for row in rows:
        row["pace_score"] = pacing.workout_pace_score(
            row.get("split_delta_seconds"), row.get("pace_rating")
        )
    return rows


@coxswain_required
@app.route("/coxswain")
def coxswain_workspace():
    today = date.today()
    week_start, week_end = _parse_week_param(request.args.get("week"), today)
    prev_week = week_start - timedelta(days=7)
    next_week = week_start + timedelta(days=7)
    filter_status = request.args.get("filter", "all")

    athletes: list[dict] = []
    conn = get_db_connection()
    if conn:
        try:
            athletes = _fetch_team_athletes(conn, week_start, week_end)
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) != 1146:
                raise
            flash(TRACKER_TABLES_MSG, "error")
        finally:
            conn.close()

    on_track = sum(1 for a in athletes if a["meets_weekly_target"])
    total_rowers = len(athletes)
    unverified_total = sum(a["unverified_count"] for a in athletes)

    if filter_status == "on_track":
        athletes = [a for a in athletes if a["meets_weekly_target"]]
    elif filter_status == "behind":
        athletes = [a for a in athletes if not a["meets_weekly_target"]]
    elif filter_status == "unverified":
        athletes = [a for a in athletes if a["unverified_count"] > 0]

    behind_count = total_rowers - on_track

    return render_template(
        "coxswain_workspace.html",
        athletes=athletes,
        week_start=week_start,
        week_end=week_end,
        prev_week_iso=prev_week.isoformat(),
        next_week_iso=next_week.isoformat(),
        filter_status=filter_status,
        on_track=on_track,
        behind_count=behind_count,
        total_rowers=total_rowers,
        unverified_total=unverified_total,
        weekly_target=COXSWAIN_WEEKLY_TARGET,
        today=today,
    )


@coxswain_required
@app.route("/coxswain/athlete/<path:username>")
def coxswain_athlete(username: str):
    username = username.strip()
    if not username:
        flash("Athlete not found.", "error")
        return redirect(url_for("coxswain_workspace"))

    today = date.today()
    week_start, week_end = _week_bounds_mon_sun(today)
    chart = pacing.load_chart()
    workout_types = chart.get("workout_types", {})
    profile = None
    workouts: list[dict] = []
    primary_goal = None
    goal_plan = None

    conn = get_db_connection()
    if conn is None:
        flash("Database unavailable.", "error")
        return redirect(url_for("coxswain_workspace"))

    try:
        _ensure_user_profile_columns(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            SELECT username, two_k_seconds, six_k_seconds, is_coxswain, streak_count
            FROM rowing_users WHERE username = %s
            """,
            (username,),
        )
        profile = cur.fetchone()
        cur.close()

        if not profile or profile.get("is_coxswain"):
            flash("Athlete not found.", "error")
            return redirect(url_for("coxswain_workspace"))

        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            SELECT id, title, target_seconds, target_date, is_completed
            FROM erg_goals WHERE username = %s
            ORDER BY is_completed ASC, target_date ASC
            """,
            (username,),
        )
        goals = cur.fetchall()
        cur.close()

        for g in goals:
            td = g.get("target_date")
            g["days_left"] = (td - today).days if td else None

        primary_goal = next((g for g in goals if not g.get("is_completed")), None)
        profile_two_k = (
            float(profile["two_k_seconds"])
            if profile.get("two_k_seconds") is not None
            else None
        )
        if primary_goal and profile_two_k is not None and primary_goal.get("target_seconds"):
            goal_plan = pacing.build_goal_plan(
                chart,
                float(primary_goal["target_seconds"]),
                profile_two_k,
                primary_goal.get("days_left"),
            )

        workouts = _fetch_athlete_workouts(conn, username)

        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            SELECT COUNT(*) AS c FROM erg_workouts
            WHERE username = %s AND workout_date >= %s AND workout_date <= %s
            """,
            (username, week_start, week_end),
        )
        workouts_week = int(cur.fetchone()["c"])
        cur.close()
    except mysql.connector.Error as err:
        if getattr(err, "errno", None) != 1146:
            raise
        flash(TRACKER_TABLES_MSG, "error")
        return redirect(url_for("coxswain_workspace"))
    finally:
        conn.close()

    verified_count = sum(1 for w in workouts if w.get("verified_at"))
    unverified_count = len(workouts) - verified_count

    return render_template(
        "coxswain_athlete.html",
        athlete=profile,
        display_name=_display_name(username),
        goals=goals,
        primary_goal=primary_goal,
        goal_plan=goal_plan,
        workouts=workouts,
        workout_types=workout_types,
        workouts_week=workouts_week,
        week_start=week_start,
        week_end=week_end,
        weekly_target=COXSWAIN_WEEKLY_TARGET,
        verified_count=verified_count,
        unverified_count=unverified_count,
    )


@coxswain_required
@app.route("/coxswain/workouts/<int:workout_id>/verify", methods=["POST"])
def coxswain_verify_workout(workout_id: int):
    verifier = session["user"]
    conn = get_db_connection()
    if conn is None:
        flash("Database unavailable.", "error")
        return redirect(url_for("coxswain_workspace"))

    redirect_to = request.form.get("next") or url_for("coxswain_workspace")
    try:
        _ensure_workout_verification_columns(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT id, username FROM erg_workouts WHERE id = %s",
            (workout_id,),
        )
        row = cur.fetchone()
        if not row:
            flash("Workout not found.", "error")
            return redirect(redirect_to)

        cur.execute(
            """
            UPDATE erg_workouts
            SET verified_at = NOW(), verified_by = %s
            WHERE id = %s
            """,
            (verifier, workout_id),
        )
        conn.commit()
        cur.close()
        flash(f"Verified workout for {_display_name(row['username'])}.", "success")
    except mysql.connector.Error as err:
        conn.rollback()
        print(f"Coxswain verify error: {err}")
        flash("Could not verify workout.", "error")
    finally:
        conn.close()

    return redirect(redirect_to)


@coxswain_required
@app.route("/coxswain/workouts/<int:workout_id>/unverify", methods=["POST"])
def coxswain_unverify_workout(workout_id: int):
    conn = get_db_connection()
    if conn is None:
        flash("Database unavailable.", "error")
        return redirect(url_for("coxswain_workspace"))

    redirect_to = request.form.get("next") or url_for("coxswain_workspace")
    try:
        _ensure_workout_verification_columns(conn)
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE erg_workouts
            SET verified_at = NULL, verified_by = NULL
            WHERE id = %s
            """,
            (workout_id,),
        )
        conn.commit()
        cur.close()
        flash("Verification removed.", "info")
    except mysql.connector.Error as err:
        conn.rollback()
        print(f"Coxswain unverify error: {err}")
        flash("Could not update workout.", "error")
    finally:
        conn.close()

    return redirect(redirect_to)


@app.route("/admin/password", methods=["GET", "POST"])
@admin_required
def admin_set_password():
    """Replace a password with a new hash. The previous password cannot be read back."""
    if request.method == "GET":
        return render_template("admin_set_password.html", mail_enabled=smtp_mail_enabled())

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    confirm = request.form.get("password_confirm", "")
    if not is_valid_usd_email(username):
        flash("Enter the rower's @sandiego.edu email.", "error")
        return render_template("admin_set_password.html", mail_enabled=smtp_mail_enabled()), 400
    rule_error = _password_rule_error(password, confirm)
    if rule_error:
        flash(rule_error, "error")
        return render_template("admin_set_password.html", mail_enabled=smtp_mail_enabled()), 400

    conn = get_db_connection()
    if conn is None:
        flash("Unable to reach the database. Please try again later.", "error")
        return render_template("admin_set_password.html", mail_enabled=smtp_mail_enabled()), 503

    try:
        try:
            _ensure_password_reset_table(conn)
        except mysql.connector.Error as token_err:
            conn.rollback()
            print(f"Password reset token table error: {token_err}")
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT username FROM rowing_users WHERE LOWER(username) = LOWER(%s)",
            (username.lower(),),
        )
        row = cur.fetchone()
        if not row:
            cur.close()
            flash("No account uses that email.", "error")
            return render_template("admin_set_password.html", mail_enabled=smtp_mail_enabled()), 404
        _save_password(cur, row["username"], password)
        now = _utc_now_naive()
        if _password_reset_table_ready:
            cur.execute(
                """
                UPDATE password_reset_tokens
                SET used_at = %s
                WHERE username = %s AND used_at IS NULL
                """,
                (now, row["username"]),
            )
        conn.commit()
        cur.close()
    except (mysql.connector.Error, ValueError) as err:
        conn.rollback()
        print(f"Admin password update error: {err}")
        flash("Could not update that password.", "error")
        return render_template("admin_set_password.html", mail_enabled=smtp_mail_enabled()), 500
    finally:
        conn.close()

    flash(
        f"New password saved for {row['username']}. Share it with them directly. The previous password no longer works.",
        "success",
    )
    return redirect(url_for("admin_set_password"))


# ── Admin — WhatsApp scan queue ──────────────────────────────────────────────

@admin_required
@app.route("/admin/scans")
def admin_scans():
    status_filter = request.args.get("status", "")
    valid_statuses = {"pending", "matched", "rejected", "no_user", "processing"}
    scans: list = []
    counts: dict = {}

    try:
        ocr_processor.link_unmatched_scans()
    except mysql.connector.Error as link_err:
        print(f"Scan link error: {link_err}")

    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor(dictionary=True)
            cur.execute(
                """
                SELECT status,
                       SUM(
                         CASE
                           WHEN status = 'no_user'
                            AND matched_username IS NOT NULL
                            AND matched_username != ''
                           THEN 0
                           ELSE 1
                         END
                       ) AS n
                FROM pending_whatsapp_scans
                GROUP BY status
                """
            )
            counts = {row["status"]: int(row["n"]) for row in cur.fetchall()}

            base_q = """
                SELECT id, image_path, sender_phone, received_at, status,
                       matched_username, detected_split_seconds,
                       detected_distance_meters, workout_id, processed_at
                FROM pending_whatsapp_scans
                {where}
                ORDER BY received_at DESC
                LIMIT 120
            """
            if status_filter == "no_user":
                cur.execute(
                    base_q.format(
                        where=(
                            "WHERE status = 'no_user' "
                            "AND (matched_username IS NULL OR matched_username = '')"
                        )
                    )
                )
            elif status_filter in valid_statuses:
                cur.execute(base_q.format(where="WHERE status = %s"), (status_filter,))
            else:
                cur.execute(base_q.format(where=""))
            scans = cur.fetchall()
            cur.close()
        except mysql.connector.Error as err:
            if getattr(err, "errno", None) == 1146:
                flash("Run wa_schema.sql against your database first.", "error")
            else:
                raise
        finally:
            conn.close()

    total_pending = counts.get("pending", 0)
    return render_template(
        "admin_scans.html",
        scans=scans,
        counts=counts,
        total_pending=total_pending,
        status_filter=status_filter,
        format_split=pacing.format_split,
        is_admin=True,
    )


@admin_required
@app.route("/admin/scans/process-pending", methods=["POST"])
def admin_scans_process_pending():
    result = ocr_processor.process_all_pending()
    if result.get("blocked"):
        flash(
            f"{result['blocked']} {result.get('waiting', 0)} scan(s) are still waiting.",
            "error",
        )
    else:
        flash(
            f"OCR batch complete — {result['processed']} processed, {result['errors']} errors, "
            f"{result.get('waiting', 0)} waiting, {result.get('logged', 0)} logged as workouts.",
            "success" if result["errors"] == 0 else "error",
        )
    return redirect(url_for("admin_scans"))


def _flash_wa_result(ok: bool, detail: str) -> None:
    flash(detail, "success" if ok else "error")


@app.route("/admin/whatsapp")
@admin_required
def admin_whatsapp():
    return render_template("admin_whatsapp.html", wa=_whatsapp_admin_snapshot())


@app.route("/admin/whatsapp/status")
@admin_required
def admin_whatsapp_status():
    return jsonify(_whatsapp_admin_snapshot())


@app.route("/admin/whatsapp/restart", methods=["POST"])
@admin_required
def admin_whatsapp_restart():
    """Stop the recorded scraper, if it is ours, and start one with the saved login."""
    ok, detail = _restart_scraper(drop_session=False)
    _flash_wa_result(ok, detail)
    return redirect(url_for("admin_whatsapp"))


@app.route("/admin/whatsapp/reauth", methods=["POST"])
@admin_required
def admin_whatsapp_reauth():
    """Stop the scraper and start a new login. The QR code is shown on WA Login."""
    ok, detail = _restart_scraper(drop_session=True)
    _flash_wa_result(ok, detail)
    return redirect(url_for("admin_whatsapp"))


@app.route("/admin/whatsapp/offline", methods=["POST"])
@admin_required
def admin_whatsapp_offline():
    """Stop the scraper and rewrite the status file so it no longer says logged in."""
    ok, detail = _mark_whatsapp_offline()
    _flash_wa_result(ok, detail)
    return redirect(url_for("admin_whatsapp"))


@app.route("/admin/whatsapp/run", methods=["POST"])
@admin_required
def admin_whatsapp_run():
    """Queue a private-scan pass or a group scrape on the scraper that is already signed in."""
    action = (request.form.get("action") or "wake").strip()
    scan_raw = (request.form.get("scan_id") or "").strip()
    scan_id = int(scan_raw) if scan_raw.isdigit() else None
    if action == "group":
        try:
            _WA_GROUP_SCRAPE.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
        except OSError as err:
            flash(f"Could not queue the group scrape: {err}", "error")
            return redirect(url_for("admin_whatsapp"))
        _append_scraper_log("Admin queued a workouts-group scrape. No new browser was started.")
        flash(
            "The workouts group scrape is queued for the scraper that is already running. A new browser was not started.",
            "success",
        )
        return redirect(url_for("admin_whatsapp"))

    if action == "requeue":
        link = _whatsapp_link_status()
        changed = _requeue_private_scans(include_running=not link.get("connected"))
        _wake_private_scan()
        if changed:
            lead = f"Requeued {changed} scan{'s' if changed != 1 else ''}."
        else:
            lead = "There were no failed scans to requeue."
        flash(f"{lead} The signed-in scraper will pick them up. A new browser was not started.", "success")
        return redirect(url_for("admin_whatsapp"))

    if action == "requeue_one":
        if scan_id is None:
            flash("That scan could not be requeued.", "error")
            return redirect(url_for("admin_whatsapp"))
        changed = _requeue_private_scans(scan_id=scan_id, include_running=True)
        _wake_private_scan()
        if not changed:
            flash("That scan was not waiting to be requeued.", "info")
        else:
            flash(f"Scan {scan_id} is queued again for the signed-in scraper. A new browser was not started.", "success")
        return redirect(url_for("admin_whatsapp"))

    _wake_private_scan()
    flash("Queued scans were nudged. The signed-in scraper will run them. A new browser was not started.", "success")
    return redirect(url_for("admin_whatsapp"))


@app.route("/admin/whatsapp/qr.png")
@admin_required
def admin_whatsapp_qr():
    if not _WA_QR.is_file():
        return "No QR code yet", 404
    return send_file(_WA_QR, mimetype="image/png", max_age=0)


@admin_required
@app.route("/admin/scans/<int:scan_id>")
def admin_scan_detail(scan_id):
    conn = get_db_connection()
    scan = None
    all_users: list = []
    goals_by_user: dict = {}

    if conn:
        try:
            cur = conn.cursor(dictionary=True)
            cur.execute("SELECT * FROM pending_whatsapp_scans WHERE id = %s", (scan_id,))
            scan = cur.fetchone()

            cur.execute("SELECT username FROM rowing_users ORDER BY username")
            all_users = [r["username"] for r in cur.fetchall()]

            for uname in all_users:
                cur.execute(
                    "SELECT id, title, target_seconds FROM erg_goals "
                    "WHERE username = %s ORDER BY target_date",
                    (uname,),
                )
                goals = cur.fetchall()
                if goals:
                    goals_by_user[uname] = goals

            cur.close()
        except mysql.connector.Error as err:
            print(f"Admin scan detail error: {err}")
            flash("Database error loading scan.", "error")
            return redirect(url_for("admin_scans"))
        finally:
            conn.close()

    if not scan:
        flash("Scan not found.", "error")
        return redirect(url_for("admin_scans"))

    received = scan.get("received_at")
    if isinstance(received, str):
        try:
            scan["received_at"] = datetime.fromisoformat(received.replace("Z", ""))
        except ValueError:
            scan["received_at"] = None
    elif received is not None and not isinstance(received, (datetime, date)):
        scan["received_at"] = None

    chart = pacing.load_chart()
    import json as _json
    from decimal import Decimal

    def _json_ready(value):
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        raise TypeError(f"{type(value).__name__} is not JSON serializable")

    return render_template(
        "admin_scan_detail.html",
        scan=scan,
        all_users=all_users,
        goals_by_user_json=_json.dumps(
            {u: [{"id": g["id"], "title": g["title"],
                  "target_seconds": g["target_seconds"]} for g in gs]
             for u, gs in goals_by_user.items()},
            default=_json_ready,
        ),
        workout_types=chart.get("workout_types", {}),
        format_split=pacing.format_split,
        today_iso=date.today().isoformat(),
        is_admin=True,
    )


@admin_required
@app.route("/admin/scans/<int:scan_id>/image")
def admin_scan_image(scan_id):
    conn = get_db_connection()
    image_path = None
    if conn:
        try:
            cur = conn.cursor(dictionary=True)
            cur.execute(
                "SELECT image_path FROM pending_whatsapp_scans WHERE id = %s", (scan_id,)
            )
            row = cur.fetchone()
            if row:
                image_path = row["image_path"]
            cur.close()
        finally:
            conn.close()

    if not image_path or not Path(image_path).exists():
        return "Image not found", 404

    return send_file(image_path)


@admin_required
@app.route("/admin/scans/<int:scan_id>/process", methods=["POST"])
def admin_scan_process(scan_id):
    result = ocr_processor.process_scan(scan_id)
    if result.get("error"):
        flash(f"OCR error: {result['error']}", "error")
    else:
        split_str = (
            pacing.format_split(result["split_seconds"])
            if result.get("split_seconds")
            else "not detected"
        )
        matched = result.get("matched_username") or "no match"
        flash(f"OCR complete — split: {split_str}, user: {matched}", "success")
    return redirect(url_for("admin_scan_detail", scan_id=scan_id))


@admin_required
@app.route("/admin/scans/<int:scan_id>/approve", methods=["POST"])
def admin_scan_approve(scan_id):
    username = (request.form.get("username") or "").strip()
    split_raw = (request.form.get("avg_split") or "").strip()
    workout_key = (request.form.get("workout_key") or "").strip()
    goal_id_raw = (request.form.get("goal_id") or "").strip()
    workout_date = request.form.get("workout_date") or date.today().isoformat()
    dist_raw = (request.form.get("distance_meters") or "").strip()
    dur_raw = (request.form.get("duration_seconds") or "").strip()
    label = (request.form.get("label") or "").strip() or None

    if not username:
        flash("Select a user account.", "error")
        return redirect(url_for("admin_scan_detail", scan_id=scan_id))

    try:
        split_seconds = pacing.parse_split(split_raw)
    except ValueError:
        flash("Enter a valid split like 1:58.5.", "error")
        return redirect(url_for("admin_scan_detail", scan_id=scan_id))

    try:
        goal_id = int(goal_id_raw)
    except (ValueError, TypeError):
        flash("Select a valid goal.", "error")
        return redirect(url_for("admin_scan_detail", scan_id=scan_id))

    distance_meters = int(dist_raw) if dist_raw.isdigit() else None
    duration_seconds = int(dur_raw) if dur_raw.isdigit() else None

    result = ocr_processor.approve_scan(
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
    if result.get("error"):
        flash(f"Could not approve: {result['error']}", "error")
        return redirect(url_for("admin_scan_detail", scan_id=scan_id))

    streak_conn = get_db_connection()
    if streak_conn:
        try:
            _update_streak(streak_conn, username, workout_date)
        finally:
            streak_conn.close()

    if result.get("steady"):
        flash(
            f"Steady workout logged for {username} — "
            f"{format_minutes((result.get('duration_seconds') or 0) / 60.0)} toward weekly target.",
            "success",
        )
    elif result.get("expected") is not None:
        flash(
            f"Workout logged for {username} — target split "
            f"{pacing.format_split(result['expected'])} ({result.get('rating')} vs chart).",
            "success",
        )
    else:
        piece = label or workout_key or "workout"
        flash(f"Workout logged for {username} — {piece}.", "success")
    return redirect(url_for("admin_scans"))


@admin_required
@app.route("/admin/scans/<int:scan_id>/reject", methods=["POST"])
def admin_scan_reject(scan_id):
    notes = (request.form.get("notes") or "").strip() or None
    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE pending_whatsapp_scans "
                "SET status='rejected', admin_notes=%s, processed_at=NOW() "
                "WHERE id = %s",
                (notes, scan_id),
            )
            conn.commit()
            cur.close()
            flash("Scan rejected.", "success")
        except mysql.connector.Error as err:
            conn.rollback()
            print(f"Scan reject error: {err}")
            flash("Could not reject scan.", "error")
        finally:
            conn.close()
    return redirect(url_for("admin_scans"))


import competition_routes

competition_routes.init_competition(app, login_required, admin_required)


if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)
