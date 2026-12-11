"""Delete every login and put every roster name back on the signup list.

Run this on the server, from the project directory. It reads
wa_scraper/.env (DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME, DB_SSL),
the same names the scraper uses. Workout rows are left in place.

    python scripts/reset_accounts.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.database import get_db_connection

conn = get_db_connection()
if conn is None:
    raise SystemExit("Could not connect. Check DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME, and DB_SSL in wa_scraper/.env.")

cur = conn.cursor()
cur.execute("SELECT COUNT(*) FROM rowing_users")
print("users_before", cur.fetchone()[0])
cur.execute("SELECT COUNT(*) FROM erg_workouts")
print("workouts_kept", cur.fetchone()[0])

try:
    cur.execute("DELETE FROM season_goals")
except Exception as err:
    conn.rollback()
    print("season_goals_skipped", type(err).__name__)

cur.execute("UPDATE roster SET claimed_by = NULL, claim_status = 'unclaimed'")
cur.execute("SET FOREIGN_KEY_CHECKS = 0")
cur.execute("DELETE FROM rowing_users")
cur.execute("SET FOREIGN_KEY_CHECKS = 1")
conn.commit()

cur.execute("SELECT COUNT(*) FROM rowing_users")
print("users_after", cur.fetchone()[0])
cur.execute(
    """
    SELECT full_name, is_coxswain, claim_status
    FROM roster
    WHERE full_name IN ('Jack Conley', 'Jack Roach') OR is_coxswain = 1
    ORDER BY full_name
    """
)
for name, cox, status in cur.fetchall():
    print("roster", name, "cox" if cox else "rower", status)

cur.close()
conn.close()
