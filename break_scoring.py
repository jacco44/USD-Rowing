"""Winter-break scoring.

Pure functions only: no database and no Flask. Team standings use sessions
inside the break window. Individual totals can use the same sessions with
no date cutoff. SkiErg, BikeErg, and rejected rows never count.

Mileage points use per-member average meters, not the raw team total, so a
7-person team is not behind an 8-person team just for having fewer people.
A coxswain with no counted meters is left out of that average. A rower with
zero meters stays in it.

Progress, per threshold workout type
------------------------------------
Only threshold pieces count: interval work like 4x10, 3x20, or 2x6k, plus
zone-3 chart pieces such as a 10k. Steady-state rows and any session whose
total split is slower than 1:50 /500m are left out.

baseline
    Coach-entered split if one is stored. Otherwise the average of the first
    ``baseline_session_count`` accepted RowErg sessions of that type dated
    before the window (the all-time view uses the first sessions overall).
recent
    Average split of the last ``recent_sessions`` accepted RowErg sessions of
    that type in the scope. Baseline sessions are not reused as the recent set.
improvement
    ``(baseline - recent) / baseline``. Positive means faster. Clamped to
    ±``improvement_cap`` and mapped to 0–100, with 0% change scoring 50.
consistency
    Share of recommended workout types with at least one counted session in
    the scope, mapped to 0–100.
rower score
    ``pace_weight * pace + consistency_weight * consistency`` when at least
    one type has both a baseline and a recent session. Otherwise the rower
    is left out of the team progress average.

Sandbagging: pre-window pieces do not add team meters, so two slow early
pieces can soften a self-logged baseline. The cap limits the payoff, a
coach baseline overrides self-logged sessions, and a baseline much slower
than the rower's 2k split is flagged. The flag does not change the score.
Someone with no coach baseline and no 2k on file can still soften the
baseline up to the cap.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Mapping, Sequence


@dataclass(frozen=True)
class Member:
    member_id: str
    name: str
    team_number: int
    is_coxswain: bool = False
    two_k_split_seconds: float | None = None
    coach_baselines: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Session:
    rower_id: str
    session_date: date
    meters: float = 0
    workout_type: str | None = None
    avg_split_seconds: float | None = None
    machine: str = "rower"
    status: str = "accepted"
    submitted_on: date | None = None
    session_id: str | None = None
    interval_splits: tuple[float, ...] = ()
    label: str | None = None
    duration_seconds: float | None = None


# Progress uses threshold work only. 1:50 /500m is 110 seconds.
PROGRESS_MAX_SPLIT_SECONDS = 110.0
THRESHOLD_TIME_MIN_SECONDS = 8 * 60
THRESHOLD_TIME_MAX_SECONDS = 30 * 60
THRESHOLD_DIST_MIN_METERS = 5000
THRESHOLD_DIST_MAX_METERS = 8000
STEADY_DISTANCE_METERS = 12000
STEADY_DURATION_SECONDS = 40 * 60
THRESHOLD_KEYS = frozenset(
    {
        "4x10",
        "ten_k",
        "two_x_6k_20",
        "hop",
        "four_thirty_thirty",
    }
)
STEADY_KEYS = frozenset(
    {
        "split_offset_plus_15",
        "split_offset_plus_18",
        "split_offset_plus_21",
        "split_offset_plus_24",
    }
)
_TIME_INTERVAL_RE = re.compile(
    r"(?P<reps>\d+)\s*[x×]\s*(?P<mins>\d+)(?::(?P<secs>\d{2}))?",
    re.I,
)
_DIST_INTERVAL_RE = re.compile(
    r"(?P<reps>\d+)\s*[x×]\s*(?P<meters>\d{4,5})\b",
    re.I,
)
_CLOCK_RE = re.compile(r"^(?P<mins>\d{1,2}):(?P<secs>\d{2})$")
_TEN_K_RE = re.compile(r"\b(?:10\s*,?\s*000\s*m|10k)\b", re.I)


def normalize_machine(value: str | None) -> str:
    v = (value or "rower").strip().lower().replace(" ", "").replace("_", "").replace("-", "")
    if v in {"skierg", "ski"}:
        return "skierg"
    if v in {"bikeerg", "bike"}:
        return "bikeerg"
    return "rower"


def machine_label(machine: str | None) -> str:
    kind = normalize_machine(machine)
    return {"rower": "RowErg", "skierg": "SkiErg", "bikeerg": "BikeErg"}[kind]


def counts_as_erg(session: Session) -> bool:
    """Accepted or flagged RowErg. Rejected and other machines do not count."""
    if (session.status or "accepted").lower() == "rejected":
        return False
    return normalize_machine(session.machine) == "rower"


def effective_split(session: Session) -> float | None:
    """Mean of interval splits when the rower entered them, else the average split."""
    splits = [float(s) for s in (session.interval_splits or ()) if s is not None]
    if splits:
        return sum(splits) / len(splits)
    if session.avg_split_seconds is None:
        return None
    return float(session.avg_split_seconds)


def total_split(session: Session) -> float | None:
    """Logged total/average split. Interval splits are only a fallback."""
    if session.avg_split_seconds is not None:
        return float(session.avg_split_seconds)
    return effective_split(session)


def _session_text(session: Session) -> str:
    return " ".join(
        part.strip()
        for part in (session.workout_type or "", session.label or "")
        if part and str(part).strip()
    )


def _parse_distance_interval(text: str) -> tuple[int, int] | None:
    match = _DIST_INTERVAL_RE.search(text or "")
    if not match:
        return None
    meters = int(match.group("meters"))
    if meters < 1000:
        return None
    return int(match.group("reps")), meters


def _parse_time_interval(text: str) -> tuple[int, int] | None:
    if _parse_distance_interval(text):
        return None
    match = _TIME_INTERVAL_RE.search(text or "")
    if not match:
        return None
    reps = int(match.group("reps"))
    mins = int(match.group("mins"))
    secs = match.group("secs")
    if secs is None:
        if mins > 60:
            return None
        work = mins * 60
    else:
        work = mins * 60 + int(secs)
    if work <= 0:
        return None
    return reps, work


def _continuous_clock_seconds(session: Session) -> int | None:
    for raw in (session.workout_type, session.label):
        text = (raw or "").strip()
        match = _CLOCK_RE.match(text)
        if match:
            return int(match.group("mins")) * 60 + int(match.group("secs"))
    return None


def _is_ten_k(session: Session) -> bool:
    key = (session.workout_type or "").strip()
    if key in {"ten_k", "10k"}:
        return True
    return bool(_TEN_K_RE.search(_session_text(session)))


def normalize_progress_key(value: str | None) -> str | None:
    """Stable progress identity for a stored key or piece label."""
    text = (value or "").strip()
    if not text:
        return None
    dummy = Session(rower_id="", session_date=date.min, workout_type=text, label=text)
    return progress_workout_type(dummy)


def progress_workout_type(session: Session) -> str | None:
    """Threshold identity used to compare like pieces. None if this is not threshold."""
    key = (session.workout_type or "").strip()
    if key in THRESHOLD_KEYS:
        return "4x10" if key == "4x10" else key
    text = _session_text(session)
    dist = _parse_distance_interval(text)
    if dist:
        reps, meters = dist
        if reps >= 2 and THRESHOLD_DIST_MIN_METERS <= meters <= THRESHOLD_DIST_MAX_METERS:
            return f"{reps}x{meters}"
        return None
    timed = _parse_time_interval(text)
    if timed:
        reps, work = timed
        if reps >= 2 and THRESHOLD_TIME_MIN_SECONDS <= work <= THRESHOLD_TIME_MAX_SECONDS:
            minutes = work // 60
            return "4x10" if reps == 4 and minutes == 10 else f"{reps}x{minutes}"
        return None
    if _is_ten_k(session):
        return "ten_k"
    clock = _continuous_clock_seconds(session)
    if clock is not None and 20 * 60 <= clock <= 30 * 60:
        return f"{clock // 60}:00"
    if key in {"20:00", "30:00"}:
        return key
    return None


def session_duration_seconds(session: Session) -> float | None:
    if session.duration_seconds is not None and float(session.duration_seconds) > 0:
        return float(session.duration_seconds)
    split = total_split(session)
    if session.meters and split:
        return (float(session.meters) / 500.0) * split
    return None


def is_steady_for_progress(session: Session) -> bool:
    """Steady volume does not feed the progress score."""
    key = (session.workout_type or "").strip()
    if key in STEADY_KEYS:
        return True
    if progress_workout_type(session):
        return False
    duration = session_duration_seconds(session)
    if duration is not None and duration > STEADY_DURATION_SECONDS:
        return True
    if float(session.meters or 0) >= STEADY_DISTANCE_METERS and not _is_ten_k(session):
        return True
    return False


def counts_for_progress(
    session: Session,
    max_split: float = PROGRESS_MAX_SPLIT_SECONDS,
) -> bool:
    """Threshold RowErg with a total split of 1:50 or faster."""
    if not counts_as_erg(session):
        return False
    split = total_split(session)
    if split is None or split > float(max_split):
        return False
    if is_steady_for_progress(session):
        return False
    return progress_workout_type(session) is not None


def _coach_baseline_split(member: Member, workout_type: str) -> float | None:
    baselines = member.coach_baselines or {}
    direct = baselines.get(workout_type)
    if direct is not None and float(direct) > 0:
        return float(direct)
    for key, value in baselines.items():
        if normalize_progress_key(key) == workout_type and value is not None and float(value) > 0:
            return float(value)
    return None


def in_window(session: Session, start: date | None, end: date | None) -> bool:
    if start is None or end is None:
        return False
    return start <= session.session_date <= end


def counts_for_team(
    session: Session,
    start: date | None,
    end: date | None,
    log_deadline: date | None = None,
) -> bool:
    """Team math: in-window RowErg that was logged by the deadline, if one is set."""
    if not counts_as_erg(session):
        return False
    if not in_window(session, start, end):
        return False
    if log_deadline is not None and session.submitted_on is not None:
        if session.submitted_on > log_deadline:
            return False
    return True


def counts_for_individual(
    session: Session,
    scope: str,
    start: date | None,
    end: date | None,
) -> bool:
    """Individual math ignores the log deadline. Scope is 'window' or 'all'."""
    if not counts_as_erg(session):
        return False
    if scope == "window":
        return in_window(session, start, end)
    return True


def is_blocking_duplicate(existing: Sequence[Session], candidate: Session) -> bool:
    """Same rower, date, workout type, and meters. Rejected rows do not block a re-log."""
    cand_type = candidate.workout_type or ""
    cand_meters = int(round(candidate.meters or 0))
    for session in existing:
        if (session.status or "").lower() == "rejected":
            continue
        if session.rower_id != candidate.rower_id:
            continue
        if session.session_date != candidate.session_date:
            continue
        if (session.workout_type or "") != cand_type:
            continue
        if int(round(session.meters or 0)) != cand_meters:
            continue
        if candidate.session_id is not None and session.session_id == candidate.session_id:
            continue
        return True
    return False


def competition_phase(today: date, start: date | None, end: date | None) -> str:
    if start is None or end is None:
        return "unset"
    if today < start:
        return "before"
    if today > end:
        return "after"
    return "during"


def window_label(today: date, start: date | None, end: date | None) -> str:
    phase = competition_phase(today, start, end)
    if phase == "unset":
        return "Set the break window in Admin → Competition."
    start_s = _fmt_date(start)
    end_s = _fmt_date(end)
    if phase == "before":
        return f"Competition starts {start_s}."
    if phase == "after":
        return f"Final · counting sessions {start_s} to {end_s}."
    return f"Counting sessions {start_s} to {end_s}."


def default_individual_scope(phase: str) -> str:
    return "window" if phase == "during" else "all"


def improvement_fraction(baseline: float, recent: float) -> float:
    if baseline <= 0:
        return 0.0
    return (baseline - recent) / baseline


def improvement_score(baseline: float, recent: float, cap: float) -> float:
    """Map capped percent-faster onto 0–100. No change scores 50."""
    if cap <= 0:
        return 50.0
    clamped = max(-cap, min(cap, improvement_fraction(baseline, recent)))
    return 50.0 + (clamped / cap) * 50.0


def consistency_score(types_completed: int, types_recommended: int) -> float:
    if types_recommended <= 0:
        return 0.0
    return 100.0 * types_completed / types_recommended


def rower_progress_value(pace: float, consistency: float, pace_weight: float, consistency_weight: float) -> float:
    return pace_weight * pace + consistency_weight * consistency


def scaled_points(value: float, best: float, weight: float) -> float:
    if best <= 0 or weight <= 0:
        return 0.0
    return weight * (value / best)


def baseline_is_soft(
    baseline_split: float | None,
    two_k_split: float | None,
    threshold_seconds: float,
) -> bool:
    if baseline_split is None or two_k_split is None:
        return False
    return (baseline_split - two_k_split) > threshold_seconds


def _sort_key(session: Session) -> tuple:
    return (session.session_date, session.session_id or "")


def _baseline(
    member: Member,
    sessions: Sequence[Session],
    workout_type: str,
    *,
    scope: str,
    window_start: date | None,
    baseline_count: int,
    max_split: float,
) -> tuple[float | None, str | None, list[Session]]:
    coach = _coach_baseline_split(member, workout_type)
    if coach is not None:
        return coach, "coach", []

    pool = [
        s
        for s in sessions
        if s.rower_id == member.member_id
        and progress_workout_type(s) == workout_type
        and counts_for_progress(s, max_split)
        and effective_split(s) is not None
    ]
    if scope == "window":
        if window_start is None:
            return None, None, []
        pool = [s for s in pool if s.session_date < window_start]
    pool.sort(key=_sort_key)
    if len(pool) < baseline_count:
        return None, None, []
    used = pool[:baseline_count]
    avg = sum(effective_split(s) or 0 for s in used) / len(used)
    return avg, "sessions", used


def _recent_split(
    member: Member,
    sessions: Sequence[Session],
    workout_type: str,
    *,
    scope: str,
    window_start: date | None,
    window_end: date | None,
    recent_n: int,
    exclude_ids: set[str],
    max_split: float,
) -> float | None:
    pool = []
    for session in sessions:
        if session.rower_id != member.member_id or progress_workout_type(session) != workout_type:
            continue
        if not counts_for_progress(session, max_split) or effective_split(session) is None:
            continue
        if session.session_id and session.session_id in exclude_ids:
            continue
        if scope == "window" and not in_window(session, window_start, window_end):
            continue
        pool.append(session)
    if not pool:
        return None
    pool.sort(key=_sort_key)
    chosen = pool[-max(1, recent_n) :]
    return sum(effective_split(s) or 0 for s in chosen) / len(chosen)


def _types_completed(
    member: Member,
    sessions: Sequence[Session],
    recommended: Sequence[str],
    *,
    scope: str,
    window_start: date | None,
    window_end: date | None,
) -> int:
    wanted = set(recommended)
    found: set[str] = set()
    for session in sessions:
        if session.rower_id != member.member_id or session.workout_type not in wanted:
            continue
        if not counts_for_individual(session, scope, window_start, window_end):
            continue
        found.add(session.workout_type or "")
    return len(found)


def member_progress(
    member: Member,
    sessions: Sequence[Session],
    *,
    recommended: Sequence[str],
    scope: str,
    window_start: date | None,
    window_end: date | None,
    scoring: Mapping[str, float],
) -> dict:
    """Progress for one rower. ``score`` is None when there is no comparable pace data."""
    cap = float(scoring.get("improvement_cap", 0.15))
    recent_n = int(scoring.get("recent_sessions", 3))
    baseline_count = int(scoring.get("baseline_session_count", 2))
    pace_weight = float(scoring.get("pace_weight", 0.7))
    consistency_weight = float(scoring.get("consistency_weight", 0.3))
    flag_gap = float(scoring.get("baseline_flag_seconds_slower_than_2k_split", 40))
    max_split = float(scoring.get("progress_max_split_seconds", PROGRESS_MAX_SPLIT_SECONDS))

    tracked = [key for key in recommended if key]
    use_consistency = bool(tracked)
    if not tracked:
        found = {
            progress_workout_type(session)
            for session in sessions
            if session.rower_id == member.member_id and counts_for_progress(session, max_split)
        }
        for key in member.coach_baselines or {}:
            normalized = normalize_progress_key(key)
            if normalized:
                found.add(normalized)
        tracked = sorted(key for key in found if key)

    type_rows = []
    pace_scores: list[float] = []
    flags: list[str] = []
    for workout_type in tracked:
        baseline, source, used = _baseline(
            member,
            sessions,
            workout_type,
            scope=scope,
            window_start=window_start,
            baseline_count=baseline_count,
            max_split=max_split,
        )
        exclude = {s.session_id for s in used if s.session_id}
        recent = None
        score = None
        if baseline is not None:
            recent = _recent_split(
                member,
                sessions,
                workout_type,
                scope=scope,
                window_start=window_start,
                window_end=window_end,
                recent_n=recent_n,
                exclude_ids=exclude,
                max_split=max_split,
            )
            if recent is not None:
                score = improvement_score(baseline, recent, cap)
                pace_scores.append(score)
            if source == "sessions" and baseline_is_soft(baseline, member.two_k_split_seconds, flag_gap):
                flags.append(workout_type)
        type_rows.append(
            {
                "workout_type": workout_type,
                "baseline": baseline,
                "baseline_source": source,
                "recent": recent,
                "pace_score": score,
                "soft_baseline": workout_type in flags,
            }
        )

    done = _types_completed(
        member,
        sessions,
        tracked if use_consistency else [],
        scope=scope,
        window_start=window_start,
        window_end=window_end,
    )
    consistency = consistency_score(done, len(tracked)) if use_consistency else None
    pace = sum(pace_scores) / len(pace_scores) if pace_scores else None
    score = None
    if pace is not None:
        score = (
            rower_progress_value(pace, consistency, pace_weight, consistency_weight)
            if use_consistency
            else pace
        )
    return {
        "score": score,
        "pace": pace,
        "consistency": consistency,
        "types_completed": done,
        "types_recommended": len(tracked) if use_consistency else 0,
        "enough": score is not None,
        "types": type_rows,
        "soft_baselines": flags,
    }


def meters_for(
    member: Member,
    sessions: Sequence[Session],
    *,
    scope: str,
    window_start: date | None,
    window_end: date | None,
    log_deadline: date | None,
    for_team: bool,
) -> float:
    total = 0.0
    for session in sessions:
        if session.rower_id != member.member_id:
            continue
        if for_team:
            ok = counts_for_team(session, window_start, window_end, log_deadline)
        else:
            ok = counts_for_individual(session, scope, window_start, window_end)
        if ok:
            total += float(session.meters or 0)
    return total


def workout_count_for(
    member: Member,
    sessions: Sequence[Session],
    *,
    scope: str,
    window_start: date | None,
    window_end: date | None,
) -> int:
    return sum(
        1
        for session in sessions
        if session.rower_id == member.member_id
        and counts_for_individual(session, scope, window_start, window_end)
    )


def _counts_in_meter_average(member: Member, meters: float) -> bool:
    if member.is_coxswain and meters <= 0:
        return False
    return True


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def weekly_meters(
    member: Member,
    sessions: Sequence[Session],
    *,
    scope: str,
    window_start: date | None,
    window_end: date | None,
) -> list[dict]:
    buckets: dict[date, float] = {}
    for session in sessions:
        if session.rower_id != member.member_id:
            continue
        if not counts_for_individual(session, scope, window_start, window_end):
            continue
        start = week_start(session.session_date)
        buckets[start] = buckets.get(start, 0.0) + float(session.meters or 0)
    return [
        {"week_start": day, "meters": buckets[day]}
        for day in sorted(buckets)
    ]


def personal_bests(
    member: Member,
    sessions: Sequence[Session],
    *,
    scope: str,
    window_start: date | None,
    window_end: date | None,
) -> list[dict]:
    best_split: dict[str, Session] = {}
    best_meters: dict[str, Session] = {}
    for session in sessions:
        if session.rower_id != member.member_id:
            continue
        if not counts_for_individual(session, scope, window_start, window_end):
            continue
        key = session.workout_type or "other"
        split = effective_split(session)
        if split is not None:
            current = best_split.get(key)
            if current is None or split < (effective_split(current) or 10**9):
                best_split[key] = session
        current_m = best_meters.get(key)
        if current_m is None or float(session.meters or 0) > float(current_m.meters or 0):
            best_meters[key] = session
    keys = sorted(set(best_split) | set(best_meters))
    rows = []
    for key in keys:
        split_session = best_split.get(key)
        meter_session = best_meters.get(key)
        rows.append(
            {
                "workout_type": key,
                "best_split": effective_split(split_session) if split_session else None,
                "best_split_date": split_session.session_date if split_session else None,
                "most_meters": float(meter_session.meters or 0) if meter_session else None,
                "most_meters_date": meter_session.session_date if meter_session else None,
            }
        )
    return rows


def series_for_type(
    member: Member,
    sessions: Sequence[Session],
    workout_type: str,
    *,
    scope: str,
    window_start: date | None,
    window_end: date | None,
) -> list[dict]:
    rows = []
    for session in sessions:
        if session.rower_id != member.member_id or session.workout_type != workout_type:
            continue
        if not counts_for_individual(session, scope, window_start, window_end):
            continue
        split = effective_split(session)
        if split is None:
            continue
        rows.append({"date": session.session_date, "split": split, "meters": float(session.meters or 0)})
    rows.sort(key=lambda row: row["date"])
    return rows


def build_competition(
    members: Sequence[Member],
    sessions: Sequence[Session],
    challenges: Mapping[int, float],
    *,
    window_start: date | None,
    window_end: date | None,
    log_deadline: date | None,
    recommended: Sequence[str],
    scoring: Mapping[str, float],
    today: date,
) -> dict:
    """Team standings plus per-rower window and all-time figures."""
    mileage_weight = float(scoring.get("mileage_points", 50))
    progress_weight = float(scoring.get("progress_points", 20))
    challenge_cap = float(scoring.get("challenge_points", 30))

    individuals = []
    meters_by_member: dict[str, float] = {}
    progress_by_member: dict[str, dict] = {}
    for member in members:
        team_meters = meters_for(
            member,
            sessions,
            scope="window",
            window_start=window_start,
            window_end=window_end,
            log_deadline=log_deadline,
            for_team=True,
        )
        meters_by_member[member.member_id] = team_meters
        window_progress = member_progress(
            member,
            sessions,
            recommended=recommended,
            scope="window",
            window_start=window_start,
            window_end=window_end,
            scoring=scoring,
        )
        all_progress = member_progress(
            member,
            sessions,
            recommended=recommended,
            scope="all",
            window_start=window_start,
            window_end=window_end,
            scoring=scoring,
        )
        progress_by_member[member.member_id] = window_progress
        individuals.append(
            {
                "member": member,
                "team_meters": team_meters,
                "window_meters": meters_for(
                    member,
                    sessions,
                    scope="window",
                    window_start=window_start,
                    window_end=window_end,
                    log_deadline=None,
                    for_team=False,
                ),
                "all_time_meters": meters_for(
                    member,
                    sessions,
                    scope="all",
                    window_start=window_start,
                    window_end=window_end,
                    log_deadline=None,
                    for_team=False,
                ),
                "window_workouts": workout_count_for(
                    member, sessions, scope="window", window_start=window_start, window_end=window_end
                ),
                "all_time_workouts": workout_count_for(
                    member, sessions, scope="all", window_start=window_start, window_end=window_end
                ),
                "window_progress": window_progress,
                "all_time_progress": all_progress,
                "in_meter_average": _counts_in_meter_average(member, team_meters),
            }
        )

    team_numbers = sorted({m.team_number for m in members})
    teams = []
    for number in team_numbers:
        group = [row for row in individuals if row["member"].team_number == number]
        total = sum(row["team_meters"] for row in group)
        counted = [row for row in group if row["in_meter_average"]]
        average = total / len(counted) if counted else 0.0
        qualified = [
            row["window_progress"]["score"]
            for row in group
            if row["window_progress"]["enough"]
        ]
        progress_average = sum(qualified) / len(qualified) if qualified else None
        raw_challenge = float(challenges.get(number, 0) or 0)
        challenge = max(0.0, min(challenge_cap, raw_challenge))
        teams.append(
            {
                "team_number": number,
                "roster_size": len(group),
                "counted_members": len(counted),
                "total_meters": total,
                "average_meters": average,
                "progress_average": progress_average,
                "progress_members": len(qualified),
                "challenge_points": challenge,
            }
        )

    best_average = max((team["average_meters"] for team in teams), default=0.0)
    best_progress = max((team["progress_average"] or 0.0 for team in teams), default=0.0)
    for team in teams:
        team["mileage_points"] = scaled_points(team["average_meters"], best_average, mileage_weight)
        team["progress_points"] = scaled_points(team["progress_average"] or 0.0, best_progress, progress_weight)
        team["overall"] = team["mileage_points"] + team["progress_points"] + team["challenge_points"]

    teams.sort(key=lambda team: (-team["overall"], -team["average_meters"], team["team_number"]))
    phase = competition_phase(today, window_start, window_end)
    return {
        "phase": phase,
        "label": window_label(today, window_start, window_end),
        "teams": teams,
        "individuals": individuals,
        "best_average_meters": best_average,
        "best_progress": best_progress,
    }


def excluded_reason(session: Session) -> str | None:
    """Why a stored session is left out of meters, progress, and goals. None if it counts."""
    if (session.status or "accepted").lower() == "rejected":
        return "Rejected — not counted"
    kind = normalize_machine(session.machine)
    if kind == "skierg":
        return "Not counted (SkiErg)"
    if kind == "bikeerg":
        return "Not counted (BikeErg)"
    if (session.status or "accepted").lower() == "flagged":
        return "Flagged — still counted until an admin rejects it"
    return None


def _fmt_date(value: date | None) -> str:
    if value is None:
        return ""
    return f"{value.strftime('%b')} {value.day}"
