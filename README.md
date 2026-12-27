# USD-Rowing

Workout log for USD Men's Rowing: pacing-chart goals, individual erg history, and the winter-break mileage competition.

The competition is individual only. Team standings are a roll-up of each rower's own RowErg sessions. There is no team workout entry and no Winter Camp tracking.

## Break window

Dates live in `data/break_competition.json` under `window`, and on **Admin → Competition**. Times are calendar dates in `America/Los_Angeles`. The start and end are inclusive.

- Team standings (meters, progress, overall score) use sessions whose **session date** is inside the window. The time the rower submitted the log does not matter, so a piece done on the last day and entered the next morning still counts.
- Individual meters, personal bests, charts, workouts completed, and personal goals ignore the window. Each individual page has a **Break window only / All time** toggle.
- `log_deadline` is optional and off when it is `null`. When it is set, an in-window session counts for the **team** only if it was logged on or before that date. Individual pages still ignore it.
- Before the window, team standings say the competition has not started. After the end date they are labeled final. Individual pages keep updating.
- Sessions before the window can form a baseline. They never add team meters.

Leave `start` and `end` as `null` until the dates are set. Progress follows the workout type on each logged session. There is no separate coach workout list.

## Teams, roster numbers, weights

`roster` in `data/break_competition.json` is the seed: full name, team number, and coxswain flag. It is loaded once per name. Later edits in admin are kept; seeding again does not overwrite a team change.

Change someone's team in **Admin → Competition** (the team dropdown on their row) or, before the database has been seeded, by editing `team` in the JSON file.

Roster numbers start blank. Fill them in on the admin roster row. The signup dropdown shows `Name · #number` when a number exists, and always shows the full name (Jack Conley and Jack Roach stay distinct).

Scoring weights are the `scoring` object in the same file, and the same form on the admin page:

| Key | Default | Role |
| --- | --- | --- |
| `mileage_points` | 50 | Per-member average meters, scaled to the best team |
| `progress_points` | 20 | Average of rowers who have comparable pace data |
| `challenge_points` | 30 | One number per team, typed by an admin |
| `pace_weight` / `consistency_weight` | 0.7 / 0.3 | Split of one rower's progress score |
| `improvement_cap` | 0.15 | Pace change is clamped to ±15% |
| `recent_sessions` | 3 | How many latest pieces are averaged |
| `baseline_session_count` | 2 | Self-logged baseline length |
| `baseline_flag_seconds_slower_than_2k_split` | 40 | Flag a soft baseline; does not change the score |

Mileage uses the **per-member average**, not the raw total, so a 7-person team is not behind an 8-person team only because it has fewer people. The total is still shown. A coxswain with no RowErg meters is left out of the average. A rower with zero meters stays in it.

Challenge points are not computed from anything in this app. Enter them on the admin page. There is no challenge log.

## Progress

Only threshold pieces count. That includes interval work such as 4x10, 3x20, 2x20, and 2x6k, plus zone-3 chart pieces such as a 10k. Steady-state rows do not count. A session whose total split is slower than 1:50 /500m does not count.

For each qualifying workout type:

- Baseline is the average of the first two accepted threshold RowErg sessions of that type **before the window**. The all-time view uses the first two sessions overall. A stored coach baseline still overrides those sessions if one was saved earlier.
- Recent pace is the average split of the last three accepted threshold RowErg sessions of that type in the view you are looking at. If interval splits were entered, their average is used instead of the single average split.
- Improvement is the percent change versus baseline. Faster is positive. It is capped, then mapped onto 0–100, and a 0% change scores 50 so a flat pace is not a zero.
- The rower score is that pace score. Only rowers with at least one comparable threshold workout are averaged into the team.

Two slow pieces before the window can soften a self-logged baseline, and those pieces do not add team meters. The cap limits how much that is worth, and a baseline far slower than the rower's 2k split is flagged for admin. Someone with no 2k on file can still move the baseline, up to the cap.

Personal goals (weekly meters, a target split, workouts per week) are private to that rower and admins. They are not part of the team score and they ignore the window. The older 2k pacing goals are unchanged.

## Accounts

New accounts pick an unclaimed roster name. The name leaves the dropdown as soon as the account is created, and the account can log immediately. Jack Conley, Jack Roach, and any coxswain who registers are admins as soon as that link is saved. An email in the `ADMIN_EMAILS` environment variable is an admin too. Admins can release a name or reassign it to an existing account.

Accounts that are not linked yet stay off the team standings until an admin attaches them. Coxswains are on the roster and can have no erg rows; averages skip them, and the rest of the app does not error.

## WhatsApp login

The scraper writes its status and a QR code for the admin page at `/admin/whatsapp`. That page shows whether WhatsApp is logged in, the live tail of `wa_scraper/scraper.log`, and buttons to restart the scraper, sign in again, correct a stale logged-in status, and run queued scans.

On the server, install dependencies in `wa_scraper` (`npm install`). The WA Login buttons start `node index.js` when the web process can see Node. If they cannot, set `NODE_BIN` to the node executable. A saved login is reused until WhatsApp rejects it or an admin chooses Sign in again. The QR code then appears on WA Login, and the same code is written into the scraper log.

## What counts

Only Concept2 RowErg meters count. SkiErg and BikeErg sessions are stored and badged **not counted** everywhere. Rejected entries stay in the database and count nowhere. Flagged entries still count until they are rejected. A second log with the same rower, date, workout, and meters is blocked unless the earlier one was rejected.

Concept2's official logbook API can import sessions (OAuth 2.0: register an app with Concept2, each rower approves access, results include the machine type). A rower can also upload a CSV they exported themselves. This app does not scrape. Logging is manual, with an optional logbook link or screenshot, until API credentials or CSV import are added.

## Tests

```text
python -m unittest tests.test_break_scoring
```

The worked example covers a 7-member team against an 8-member team, a coxswain with no data, and sessions before, inside, and after the window.
