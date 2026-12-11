"""Winter-break pages: individual leaderboard, team standings, rower detail, admin."""

from __future__ import annotations

import json
import re

import mysql.connector
from flask import flash, redirect, render_template, request, send_file, session, url_for

import competition
from scripts import pacing
from scripts.database import get_db_connection


def init_competition(app, login_required, admin_required) -> None:
    app.add_url_rule("/leaderboard", "leaderboard", login_required(leaderboard))
    app.add_url_rule("/standings", "standings", login_required(standings))
    app.add_url_rule("/me", "my_rowing", login_required(my_rowing))
    app.add_url_rule(
        "/me/goals",
        "my_season_goal_add",
        login_required(my_season_goal_add),
        methods=["POST"],
    )
    app.add_url_rule(
        "/me/goals/<int:goal_id>/delete",
        "my_season_goal_delete",
        login_required(my_season_goal_delete),
        methods=["POST"],
    )
    app.add_url_rule("/roster/<int:roster_id>", "rower_detail", login_required(rower_detail))
    app.add_url_rule(
        "/workouts/<int:workout_id>/evidence",
        "workout_evidence",
        login_required(workout_evidence),
    )
    app.add_url_rule(
        "/admin/competition",
        "admin_competition",
        admin_required(admin_competition),
        methods=["GET", "POST"],
    )
    app.add_url_rule(
        "/admin/competition/entries/<int:workout_id>",
        "admin_entry",
        admin_required(admin_entry),
        methods=["GET", "POST"],
    )

    @app.context_processor
    def inject_roster_choices():
        if request.endpoint != "register":
            return {}
        conn = get_db_connection()
        if conn is None:
            return {"roster_choices": []}
        try:
            return {"roster_choices": competition.unclaimed_roster(conn)}
        except mysql.connector.Error as err:
            print(f"Roster choices error: {err}")
            return {"roster_choices": []}
        finally:
            conn.close()

    @app.context_processor
    def inject_roster_claim():
        user = session.get("user")
        if not user:
            return {}
        conn = get_db_connection()
        if conn is None:
            return {}
        try:
            row = competition.account_row(conn, user)
        except mysql.connector.Error:
            return {}
        finally:
            conn.close()
        if not row:
            return {}
        status = (row.get("account_status") or "approved").lower()
        return {"roster_claim_pending": status != "approved"}


def _connect():
    conn = get_db_connection()
    if conn is None:
        flash("Unable to reach the database.", "error")
    return conn


def _scope() -> str:
    requested = (request.args.get("scope") or "").strip()
    return requested


def leaderboard():
    conn = _connect()
    if conn is None:
        return render_template("competition_leaderboard.html", board=None, rows=[], scope="all"), 503
    try:
        world = competition.load_world(conn)
    except mysql.connector.Error as err:
        print(f"Leaderboard error: {err}")
        flash("Could not load the leaderboard.", "error")
        return render_template("competition_leaderboard.html", board=None, rows=[], scope="all"), 500
    finally:
        conn.close()

    board = world["board"]
    scope = competition.scope_choice(_scope(), board["phase"])
    try:
        team_filter = int(request.args.get("team") or 0)
    except ValueError:
        team_filter = 0
    if team_filter not in range(1, 7):
        team_filter = 0
    start, end, _deadline = competition.window_bounds(world["config"])
    chart = pacing.load_chart().get("workout_types", {})
    recent_by_id: dict[str, list] = {}
    ordered = sorted(world["sessions"], key=lambda item: (item.session_date, item.session_id or ""), reverse=True)
    for item in ordered:
        if scope == "window" and not competition.break_scoring.in_window(item, start, end):
            continue
        bucket = recent_by_id.setdefault(item.rower_id, [])
        if len(bucket) >= 6:
            continue
        meta = chart.get(item.workout_type or "") or {}
        header = meta.get("header") if isinstance(meta, dict) else None
        split = competition.break_scoring.effective_split(item)
        bucket.append(
            {
                "date": item.session_date,
                "name": header or item.workout_type or "Workout",
                "split": pacing.format_split(split) if split is not None else None,
                "meters": item.meters,
                "note": competition.break_scoring.excluded_reason(item),
            }
        )
    mine = competition.roster_for_user(world, session["user"])
    rows = []
    for individual in world["board"]["individuals"]:
        member = individual["member"]
        if team_filter and member.team_number != team_filter:
            continue
        progress = competition.progress_for_scope(individual, scope)
        rows.append(
            {
                "roster_id": member.member_id,
                "name": member.name,
                "team_number": member.team_number,
                "is_coxswain": member.is_coxswain,
                "meters": competition.meters_for_scope(individual, scope),
                "workouts": competition.workouts_for_scope(individual, scope),
                "progress": progress["score"],
                "enough": progress["enough"],
                "is_me": mine is not None and str(mine["id"]) == member.member_id,
                "recent": recent_by_id.get(member.member_id, []),
            }
        )
    rows.sort(key=lambda row: (-(row["meters"] or 0), row["name"]))
    return render_template(
        "competition_leaderboard.html",
        board=board,
        rows=rows,
        scope=scope,
        team_filter=team_filter,
        window=world["config"].get("window") or {},
    )


def standings():
    conn = _connect()
    if conn is None:
        return render_template("standings.html", board=None), 503
    try:
        world = competition.load_world(conn)
    except mysql.connector.Error as err:
        print(f"Standings error: {err}")
        flash("Could not load team standings.", "error")
        return render_template("standings.html", board=None), 500
    finally:
        conn.close()

    board = world["board"]
    members_by_team: dict[int, list] = {}
    for individual in board["individuals"]:
        member = individual["member"]
        members_by_team.setdefault(member.team_number, []).append(
            {
                "name": member.name,
                "is_coxswain": member.is_coxswain,
                "meters": individual["team_meters"],
                "in_average": individual["in_meter_average"],
                "progress": individual["window_progress"]["score"],
                "enough": individual["window_progress"]["enough"],
            }
        )
    for group in members_by_team.values():
        group.sort(key=lambda row: row["name"])
    return render_template(
        "standings.html",
        board=board,
        members_by_team=members_by_team,
        blurb=competition.scoring_blurb(world["config"]),
        window=world["config"].get("window") or {},
    )


def my_rowing():
    return _render_self(session["user"])


def rower_detail(roster_id: int):
    user = session["user"]
    conn = _connect()
    if conn is None:
        return redirect(url_for("dashboard"))
    try:
        world = competition.load_world(conn)
        roster = next((row for row in world["roster"] if int(row["id"]) == roster_id), None)
        if roster is None:
            flash("That rower is not on the roster.", "error")
            return redirect(url_for("leaderboard"))
        from app import is_admin

        if not is_admin() and not (
            roster.get("claimed_by") == user and roster.get("claim_status") == "approved"
        ):
            flash("That page is private to the rower and the admin.", "error")
            return redirect(url_for("leaderboard"))
        scope = competition.scope_choice(_scope(), world["board"]["phase"])
        detail = competition.detail_for(world, roster_id, scope)
        goals = _goals_for(conn, roster.get("claimed_by"))
        snapshots = competition.goal_snapshot(
            goals, competition.member_sessions(world, roster_id), competition.today_local()
        )
    except mysql.connector.Error as err:
        print(f"Rower detail error: {err}")
        flash("Could not load that rower.", "error")
        return redirect(url_for("leaderboard"))
    finally:
        conn.close()

    return _detail_template(world, roster, detail, snapshots, scope, viewer_is_self=roster.get("claimed_by") == user)


def _render_self(username: str):
    conn = _connect()
    if conn is None:
        return redirect(url_for("dashboard"))
    try:
        block = competition.logging_block_message(conn, username)
        world = competition.load_world(conn)
        roster = competition.roster_for_user(world, username)
        if roster is None:
            return render_template("roster_unlinked.html")
        scope = competition.scope_choice(_scope(), world["board"]["phase"])
        detail = competition.detail_for(world, int(roster["id"]), scope)
        goals = _goals_for(conn, username)
        snapshots = competition.goal_snapshot(
            goals, competition.member_sessions(world, int(roster["id"])), competition.today_local()
        )
    except mysql.connector.Error as err:
        print(f"My rowing error: {err}")
        flash("Could not load your page.", "error")
        return redirect(url_for("dashboard"))
    finally:
        conn.close()
    return _detail_template(world, roster, detail, snapshots, scope, viewer_is_self=True)


def _detail_template(world, roster, detail, snapshots, scope, viewer_is_self: bool):
    charts = []
    for chart in detail["charts"]:
        charts.append({**chart, "line": competition.chart_line(chart["points"])})
    return render_template(
        "rower_detail.html",
        board=world["board"],
        roster=roster,
        detail=detail,
        charts=charts,
        goals=snapshots,
        scope=scope,
        workouts=[
            {"key": key, "name": (meta or {}).get("header", key)}
            for key, meta in pacing.load_chart().get("workout_types", {}).items()
        ],
        viewer_is_self=viewer_is_self,
        window=world["config"].get("window") or {},
    )


def _goals_for(conn, username: str | None) -> list[dict]:
    if not username:
        return []
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """
        SELECT id, username, goal_kind, workout_key, target_value, title
        FROM season_goals
        WHERE username = %s
        ORDER BY id
        """,
        (username,),
    )
    rows = cur.fetchall()
    cur.close()
    return rows


def my_season_goal_add():
    user = session["user"]
    conn = _connect()
    if conn is None:
        return redirect(url_for("my_rowing"))
    try:
        if competition.logging_block_message(conn, user):
            flash("Your account has to be approved before you can save a goal.", "error")
            return redirect(url_for("dashboard"))
        kind = (request.form.get("goal_kind") or "").strip()
        if kind not in {"weekly_meters", "workouts_per_week", "target_split"}:
            flash("Choose a goal type.", "error")
            return redirect(url_for("my_rowing"))
        workout_key = (request.form.get("workout_key") or "").strip() or None
        title = (request.form.get("title") or "").strip() or None
        if kind == "target_split":
            chart_keys = pacing.load_chart().get("workout_types", {})
            if workout_key not in chart_keys:
                flash("Pick a workout type.", "error")
                return redirect(url_for("my_rowing"))
            try:
                target = float(pacing.parse_split(request.form.get("target_split") or ""))
            except ValueError:
                flash("Enter the target split like 1:55.0.", "error")
                return redirect(url_for("my_rowing"))
        else:
            raw = (request.form.get("target_value") or "").strip()
            try:
                target = float(raw)
            except ValueError:
                flash("Enter a target number.", "error")
                return redirect(url_for("my_rowing"))
            workout_key = None
        if target <= 0:
            flash("The target has to be greater than zero.", "error")
            return redirect(url_for("my_rowing"))
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO season_goals (username, goal_kind, workout_key, target_value, title, created_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (user, kind, workout_key, target, title, competition.wall_now()),
        )
        conn.commit()
        cur.close()
        flash("Goal saved. It stays private to you and the admin, and it is not part of team scoring.", "success")
    except mysql.connector.Error as err:
        conn.rollback()
        print(f"Season goal error: {err}")
        flash("Could not save that goal.", "error")
    finally:
        conn.close()
    return redirect(url_for("my_rowing"))


def my_season_goal_delete(goal_id: int):
    user = session["user"]
    conn = _connect()
    if conn is None:
        return redirect(url_for("my_rowing"))
    try:
        from app import is_admin

        cur = conn.cursor()
        if is_admin():
            cur.execute("DELETE FROM season_goals WHERE id = %s", (goal_id,))
        else:
            cur.execute(
                "DELETE FROM season_goals WHERE id = %s AND username = %s",
                (goal_id, user),
            )
        conn.commit()
        cur.close()
        flash("Goal removed.", "success")
    except mysql.connector.Error as err:
        conn.rollback()
        print(f"Season goal delete error: {err}")
        flash("Could not remove that goal.", "error")
    finally:
        conn.close()
    return redirect(request.referrer or url_for("my_rowing"))


def claim_roster():
    user = session["user"]
    conn = _connect()
    if conn is None:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        try:
            roster_id = int(request.form.get("roster_id") or "")
        except ValueError:
            flash("Choose your name from the roster.", "error")
            return redirect(url_for("claim_roster"))
        try:
            _claim(conn, user, roster_id)
            flash("Claim submitted. An admin has to approve it before you can log sessions.", "success")
        except ValueError as err:
            flash(str(err), "error")
        except mysql.connector.Error as err:
            conn.rollback()
            print(f"Claim error: {err}")
            flash("Could not save that claim.", "error")
        finally:
            conn.close()
        return redirect(url_for("claim_roster"))
    try:
        world_row = competition.account_row(conn, user)
        choices = competition.unclaimed_roster(conn)
    finally:
        conn.close()
    return render_template("claim.html", pending=world_row, roster_choices=choices, block=None)


def _claim(conn, username: str, roster_id: int) -> None:
    competition.ensure_schema(conn)
    cur = conn.cursor(dictionary=True)
    cur.execute(
        "SELECT roster_id, account_status FROM rowing_users WHERE username = %s FOR UPDATE",
        (username,),
    )
    user = cur.fetchone()
    if user is None:
        raise ValueError("Account not found.")
    if user.get("roster_id") and (user.get("account_status") or "") == "approved":
        raise ValueError("This account is already linked to a roster name.")
    cur.execute(
        "SELECT id, claim_status, is_coxswain FROM roster WHERE id = %s FOR UPDATE",
        (roster_id,),
    )
    roster = cur.fetchone()
    if roster is None or roster["claim_status"] != "unclaimed":
        raise ValueError("That name was just claimed. Pick again.")
    if user.get("roster_id"):
        cur.execute(
            """
            UPDATE roster
            SET claimed_by = NULL, claim_status = 'unclaimed'
            WHERE id = %s AND claimed_by = %s
            """,
            (user["roster_id"], username),
        )
    cur.execute(
        """
        UPDATE roster
        SET claimed_by = %s, claim_status = 'pending'
        WHERE id = %s AND claim_status = 'unclaimed'
        """,
        (username, roster_id),
    )
    if cur.rowcount != 1:
        raise ValueError("That name was just claimed. Pick again.")
    cur.execute(
        """
        UPDATE rowing_users
        SET roster_id = %s, account_status = 'pending', is_coxswain = %s
        WHERE username = %s
        """,
        (roster_id, int(roster["is_coxswain"]), username),
    )
    conn.commit()
    cur.close()


def workout_evidence(workout_id: int):
    conn = _connect()
    if conn is None:
        return "Not found", 404
    try:
        competition.ensure_schema(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT username, evidence_path FROM erg_workouts WHERE id = %s",
            (workout_id,),
        )
        row = cur.fetchone()
        cur.close()
    finally:
        conn.close()
    from app import is_admin

    if not row or (row["username"] != session.get("user") and not is_admin()):
        return "Not found", 404
    path = competition.evidence_file(row.get("evidence_path"))
    if path is None:
        return "Not found", 404
    return send_file(path)


def admin_competition():
    conn = _connect()
    if conn is None:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        action = (request.form.get("action") or "").strip()
        try:
            if action == "settings":
                _save_settings()
                flash("Scoring settings saved.", "success")
            elif action == "add_workout":
                _add_workout()
                flash("Workout added to the coach's list.", "success")
            elif action == "roster":
                _save_roster_row(conn)
                flash("Roster updated.", "success")
            elif action == "challenges":
                _save_challenges(conn)
                flash("Challenge points saved.", "success")
            elif action == "baseline":
                _save_baseline(conn)
                flash("Baseline saved.", "success")
            elif action == "moderate":
                _moderate(conn)
                flash("Entry updated.", "success")
            else:
                flash("Unknown action.", "error")
        except ValueError as err:
            flash(str(err), "error")
        except mysql.connector.Error as err:
            conn.rollback()
            print(f"Admin competition error: {err}")
            flash("Could not save that change.", "error")
        finally:
            conn.close()
        return redirect(url_for("admin_competition"))

    try:
        world = competition.load_world(conn)
        entries = _recent_entries(conn)
        users = _user_choices(conn)
    except mysql.connector.Error as err:
        print(f"Admin competition load error: {err}")
        flash("Could not load the admin page.", "error")
        return redirect(url_for("dashboard"))
    finally:
        conn.close()
    return render_template(
        "admin_competition.html",
        config=world["config"],
        roster=world["roster"],
        board=world["board"],
        entries=entries,
        users=users,
        workouts=world["config"].get("workouts") or [],
        blurb=competition.scoring_blurb(world["config"]),
    )


def admin_entry(workout_id: int):
    conn = _connect()
    if conn is None:
        return redirect(url_for("admin_competition"))
    try:
        if request.method == "POST":
            try:
                _update_entry(conn, workout_id)
                flash("Entry saved.", "success")
                return redirect(url_for("admin_competition"))
            except ValueError as err:
                flash(str(err), "error")
            except mysql.connector.Error as err:
                conn.rollback()
                print(f"Entry edit error: {err}")
                flash("Could not save that entry.", "error")
        competition.ensure_schema(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM erg_workouts WHERE id = %s", (workout_id,))
        row = cur.fetchone()
        cur.close()
    finally:
        conn.close()
    if not row:
        flash("Entry not found.", "error")
        return redirect(url_for("admin_competition"))
    return render_template(
        "admin_entry.html",
        entry=row,
        workouts=competition.load_config().get("workouts") or [],
    )


def _save_settings() -> None:
    config = competition.load_config()
    start = (request.form.get("window_start") or "").strip() or None
    end = (request.form.get("window_end") or "").strip() or None
    deadline_on = request.form.get("log_deadline_enabled") == "1"
    deadline = (request.form.get("log_deadline") or "").strip() or None
    if (start is None) ^ (end is None):
        raise ValueError("Set both the start date and the end date, or leave both blank.")
    start_d = competition.parse_config_date(start)
    end_d = competition.parse_config_date(end)
    if start_d and end_d and start_d > end_d:
        raise ValueError("The window start has to be on or before the end.")
    deadline_d = None
    if deadline_on:
        if not deadline:
            raise ValueError("Pick the last day to log window sessions, or turn that setting off.")
        deadline_d = competition.parse_config_date(deadline)
    scoring = dict(config.get("scoring") or {})

    def num(name: str) -> float:
        try:
            return float(request.form.get(name) or "")
        except ValueError as err:
            raise ValueError(f"{name} must be a number.") from err

    scoring["mileage_points"] = num("mileage_points")
    scoring["progress_points"] = num("progress_points")
    scoring["challenge_points"] = num("challenge_points")
    scoring["improvement_cap"] = num("improvement_cap")
    scoring["pace_weight"] = num("pace_weight")
    scoring["consistency_weight"] = num("consistency_weight")
    scoring["recent_sessions"] = int(num("recent_sessions"))
    scoring["baseline_session_count"] = int(num("baseline_session_count"))
    scoring["baseline_flag_seconds_slower_than_2k_split"] = num(
        "baseline_flag_seconds_slower_than_2k_split"
    )
    total = scoring["mileage_points"] + scoring["progress_points"] + scoring["challenge_points"]
    if abs(total - 100) > 0.05:
        raise ValueError("Mileage, progress, and challenge points need to add up to 100.")
    if abs(scoring["pace_weight"] + scoring["consistency_weight"] - 1) > 0.02:
        raise ValueError("Pace weight and consistency weight need to add up to 1.")
    if not 0 < scoring["improvement_cap"] <= 1:
        raise ValueError("The improvement cap should be between 0 and 1 (0.15 means ±15%).")
    if scoring["recent_sessions"] < 1 or scoring["baseline_session_count"] < 1:
        raise ValueError("Recent sessions and baseline sessions both need to be at least 1.")
    for key in ("mileage_points", "progress_points", "challenge_points"):
        if scoring[key] < 0:
            raise ValueError("Point weights can't be negative.")
    config["scoring"] = scoring
    config["window"] = {
        "start": start_d.isoformat() if start_d else None,
        "end": end_d.isoformat() if end_d else None,
        "log_deadline": deadline_d.isoformat() if deadline_d else None,
    }
    competition.save_config(config)


def _add_workout() -> None:
    name = (request.form.get("workout_name") or "").strip()
    if not name:
        raise ValueError("Enter the workout name.")
    key = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "workout"
    config = competition.load_config()
    workouts = list(config.get("workouts") or [])
    if any(row.get("key") == key or row.get("name", "").lower() == name.lower() for row in workouts):
        raise ValueError("That workout is already on the list.")
    intervals_raw = (request.form.get("intervals") or "").strip()
    intervals = int(intervals_raw) if intervals_raw.isdigit() else None
    workouts.append({"key": key, "name": name, "staple": False, "intervals": intervals})
    config["workouts"] = workouts
    competition.save_config(config)


def _save_roster_row(conn) -> None:
    competition.ensure_schema(conn)
    roster_id = int(request.form.get("roster_id") or 0)
    team_number = int(request.form.get("team_number") or 0)
    if team_number not in {1, 2, 3, 4, 5, 6}:
        raise ValueError("Team must be 1 through 6.")
    number = (request.form.get("roster_number") or "").strip() or None
    intent = (request.form.get("claim_action") or "save").strip()
    reassign_email = (request.form.get("reassign_email") or "").strip().lower()
    cur = conn.cursor(dictionary=True)
    cur.execute("SELECT * FROM roster WHERE id = %s FOR UPDATE", (roster_id,))
    roster = cur.fetchone()
    if roster is None:
        raise ValueError("Roster row not found.")
    cur.execute(
        "UPDATE roster SET team_number = %s, roster_number = %s WHERE id = %s",
        (team_number, number, roster_id),
    )
    if intent == "approve":
        if not roster.get("claimed_by"):
            raise ValueError("Nobody has claimed that name yet.")
        cur.execute(
            """
            UPDATE roster SET claim_status = 'approved' WHERE id = %s
            """,
            (roster_id,),
        )
        cur.execute(
            """
            UPDATE rowing_users
            SET account_status = 'approved', roster_id = %s, is_coxswain = %s
            WHERE username = %s
            """,
            (roster_id, int(roster["is_coxswain"]), roster["claimed_by"]),
        )
    elif intent == "release":
        previous = roster.get("claimed_by")
        cur.execute(
            """
            UPDATE roster
            SET claimed_by = NULL, claim_status = 'unclaimed'
            WHERE id = %s
            """,
            (roster_id,),
        )
        if previous:
            cur.execute(
                """
                UPDATE rowing_users
                SET roster_id = NULL, account_status = 'pending'
                WHERE username = %s AND roster_id = %s
                """,
                (previous, roster_id),
            )
    elif intent == "reassign":
        if not reassign_email:
            raise ValueError("Enter the email to reassign this name to.")
        cur.execute(
            "SELECT username, roster_id FROM rowing_users WHERE LOWER(username) = LOWER(%s)",
            (reassign_email,),
        )
        target = cur.fetchone()
        if target is None:
            raise ValueError("No account uses that email yet.")
        previous = roster.get("claimed_by")
        if target.get("roster_id") and int(target["roster_id"]) != roster_id:
            cur.execute(
                """
                UPDATE roster
                SET claimed_by = NULL, claim_status = 'unclaimed'
                WHERE id = %s
                """,
                (target["roster_id"],),
            )
        if previous and previous != target["username"]:
            cur.execute(
                """
                UPDATE rowing_users
                SET roster_id = NULL, account_status = 'pending'
                WHERE username = %s AND roster_id = %s
                """,
                (previous, roster_id),
            )
        cur.execute(
            """
            UPDATE roster
            SET claimed_by = %s, claim_status = 'approved'
            WHERE id = %s
            """,
            (target["username"], roster_id),
        )
        cur.execute(
            """
            UPDATE rowing_users
            SET roster_id = %s, account_status = 'approved', is_coxswain = %s
            WHERE username = %s
            """,
            (roster_id, int(roster["is_coxswain"]), target["username"]),
        )
    conn.commit()
    cur.close()


def _save_challenges(conn) -> None:
    competition.ensure_schema(conn)
    cap = float(competition.load_config().get("scoring", {}).get("challenge_points", 30))
    cur = conn.cursor()
    for team in range(1, 7):
        raw = (request.form.get(f"challenge_{team}") or "").strip()
        if raw == "":
            points = 0.0
        else:
            try:
                points = float(raw)
            except ValueError as err:
                raise ValueError(f"Team {team} challenge points must be a number.") from err
        if points < 0 or points > cap:
            raise ValueError(f"Team {team} challenge points must be from 0 to {cap:.0f}.")
        cur.execute(
            """
            INSERT INTO team_challenge_points (team_number, points)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE points = VALUES(points)
            """,
            (team, points),
        )
    conn.commit()
    cur.close()


def _save_baseline(conn) -> None:
    competition.ensure_schema(conn)
    roster_id = int(request.form.get("roster_id") or 0)
    workout_key = (request.form.get("workout_key") or "").strip()
    chart_keys = pacing.load_chart().get("workout_types", {})
    if workout_key not in chart_keys:
        raise ValueError("Pick a workout type from the log.")
    raw = (request.form.get("baseline_split") or "").strip()
    cur = conn.cursor()
    if not raw:
        cur.execute(
            "DELETE FROM workout_baselines WHERE roster_id = %s AND workout_key = %s",
            (roster_id, workout_key),
        )
    else:
        try:
            seconds = float(pacing.parse_split(raw))
        except ValueError as err:
            raise ValueError("Enter the baseline split like 1:58.0.") from err
        if seconds <= 0:
            raise ValueError("Baseline split has to be greater than zero.")
        cur.execute(
            """
            INSERT INTO workout_baselines (roster_id, workout_key, split_seconds, note)
            VALUES (%s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE split_seconds = VALUES(split_seconds), note = VALUES(note)
            """,
            (roster_id, workout_key, seconds, "coach"),
        )
    conn.commit()
    cur.close()


def _moderate(conn) -> None:
    competition.ensure_schema(conn)
    workout_id = int(request.form.get("workout_id") or 0)
    status = (request.form.get("entry_status") or "").strip()
    if status not in {"accepted", "flagged", "rejected"}:
        raise ValueError("Status must be accepted, flagged, or rejected.")
    cur = conn.cursor()
    cur.execute(
        "UPDATE erg_workouts SET entry_status = %s WHERE id = %s",
        (status, workout_id),
    )
    if cur.rowcount == 0:
        raise ValueError("Entry not found.")
    conn.commit()
    cur.close()


def _update_entry(conn, workout_id: int) -> None:
    competition.ensure_schema(conn)
    cur = conn.cursor(dictionary=True)
    cur.execute("SELECT * FROM erg_workouts WHERE id = %s", (workout_id,))
    row = cur.fetchone()
    if row is None:
        raise ValueError("Entry not found.")
    session_date = competition.parse_config_date(request.form.get("workout_date"))
    if session_date is None:
        raise ValueError("Enter the session date.")
    meters_raw = (request.form.get("distance_meters") or "").strip()
    meters = int(meters_raw) if meters_raw.isdigit() else 0
    try:
        split_seconds = float(pacing.parse_split(request.form.get("avg_split") or ""))
    except ValueError as err:
        raise ValueError("Enter the average split like 1:58.0.") from err
    machine = (request.form.get("machine") or "rower").strip().lower()
    if machine not in {"rower", "skierg", "bikeerg"}:
        raise ValueError("Machine must be RowErg, SkiErg, or BikeErg.")
    break_key = None
    status = (request.form.get("entry_status") or "accepted").strip()
    if status not in {"accepted", "flagged", "rejected"}:
        raise ValueError("Status must be accepted, flagged, or rejected.")
    identity = break_key or row.get("workout_key") or ""
    duplicate = competition.find_duplicate(
        conn,
        row["username"],
        session_date,
        identity,
        meters,
        ignore_id=workout_id,
    )
    if duplicate and status != "rejected":
        raise ValueError(f"That matches entry #{duplicate} for the same rower, date, workout, and meters.")
    logbook = competition.clean_logbook_url(request.form.get("logbook_url"))
    cur.execute(
        """
        UPDATE erg_workouts
        SET workout_date = %s, distance_meters = %s, avg_split_seconds = %s,
            machine = %s, break_workout_key = %s, entry_status = %s, logbook_url = %s
        WHERE id = %s
        """,
        (session_date, meters, split_seconds, machine, break_key, status, logbook, workout_id),
    )
    conn.commit()
    cur.close()


def _recent_entries(conn) -> list[dict]:
    competition.ensure_schema(conn)
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(
            """
            SELECT w.id, w.username, w.workout_date, w.distance_meters, w.avg_split_seconds,
                   w.machine, w.entry_status, w.break_workout_key, w.label, w.created_at,
                   r.full_name
            FROM erg_workouts w
            LEFT JOIN roster r ON r.claimed_by = w.username
            ORDER BY w.id DESC
            LIMIT 80
            """
        )
        rows = cur.fetchall()
    except mysql.connector.Error as err:
        if getattr(err, "errno", None) == 1146:
            rows = []
        else:
            raise
    cur.close()
    return rows


def _user_choices(conn) -> list[str]:
    cur = conn.cursor()
    cur.execute("SELECT username FROM rowing_users ORDER BY username")
    rows = [row[0] for row in cur.fetchall()]
    cur.close()
    return rows


def prepare_logged_workout(user: str, form, files) -> dict:
    """Fields the existing log form adds for the break competition."""
    machine = (form.get("machine") or "rower").strip().lower()
    if machine not in {"rower", "skierg", "bikeerg"}:
        machine = "rower"
    break_key = (form.get("break_workout_key") or "").strip() or None
    if break_key == "other":
        break_key = None
    if break_key and break_key not in competition.recommended_keys():
        break_key = None
    intervals = competition.parse_interval_text(form.get("interval_splits"), pacing.parse_split)
    logbook = competition.clean_logbook_url(form.get("logbook_url"))
    evidence = competition.save_evidence(files.get("evidence") if files is not None else None)
    return {
        "machine": machine,
        "break_workout_key": break_key,
        "interval_splits": json.dumps(list(intervals)) if intervals else None,
        "logbook_url": logbook,
        "evidence_path": evidence,
        "created_at": competition.wall_now(),
        "entry_status": "accepted",
    }
