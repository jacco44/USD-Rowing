"""Shared MySQL connection configuration.

Reads the same names as the WhatsApp scraper (`DB_HOST`, `DB_PORT`,
`DB_USER`, `DB_PASSWORD`, `DB_NAME`, `DB_SSL`), including `wa_scraper/.env`.
Older `DOSQL_*` names still work when the `DB_*` ones are not set.
"""

from pathlib import Path

import mysql.connector
import os

_HERE = Path(__file__).resolve().parent
BASE_DIR = _HERE.parent if _HERE.name == "scripts" else _HERE


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _setting(*names: str, default: str | None = None) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return default


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes"}


_load_env_file(BASE_DIR / ".env")
_load_env_file(BASE_DIR / "wa_scraper" / ".env")


def connection_config() -> dict:
    port_raw = _setting("DB_PORT", "DOSQL_PORT", default="25060")
    config = {
        "user": _setting("DB_USER", "DOSQL_USER"),
        "password": _setting("DB_PASSWORD", "DOSQL_PASSWORD", default=""),
        "host": _setting("DB_HOST", "DOSQL_HOST"),
        "database": _setting("DB_NAME", "DOSQL_DATABASE"),
        "port": int(port_raw),
    }
    if _flag(_setting("DB_SSL", "DOSQL_SSL")):
        config["ssl_disabled"] = False
        config["ssl_verify_cert"] = False
        config["ssl_verify_identity"] = False
    return config


def get_db_connection():
    """Create an isolated database connection."""
    try:
        return mysql.connector.connect(**connection_config())
    except (mysql.connector.Error, TypeError, ValueError) as err:
        print(f"Database connection error: {err}")
        return None
