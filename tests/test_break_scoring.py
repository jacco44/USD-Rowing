"""Scoring math for the winter-break competition.

Worked example
--------------
Window: 15 Dec 2026 through 10 Jan 2027. Recommended types: 4x10 and 2x20.
Mileage is 50 points on per-member average meters. Progress is 20. Challenges
are a manual number out of 30.

Blue has 8 people (7 rowers + a coxswain with no erg rows).
Gold has 7 people (6 rowers + a coxswain with no erg rows).
Each counted rower has 14,000 in-window RowErg meters.

Blue total 98,000 / 7 = 14,000. Gold total 84,000 / 6 = 14,000.
Totals differ; averages match; both teams get 50 mileage points.
The coxswains are not in either denominator.

Blue rower R1 also has sessions before the window (baseline only), after the
window (individual all-time only), a SkiErg piece, and a rejected piece.
None of those change the team total. All counted RowErg meters show up on
the all-time individual view.

R1 baseline is 1:50.0 from the first two pre-window 4x10s. The last three
in-window 4x10s average 1:44.5 (5% faster). Pace score = 66.666....
Only 4x10 of the two recommended types is done, so consistency = 50.
Rower progress = 0.7 * 66.666... + 0.3 * 50 = 61.666....

Gold rower G1 is 3% slower than a coach baseline (pace score 40) and has
completed both recommended types (consistency 100). Progress = 58.
Steady-state rows and splits slower than 1:50 do not enter the progress score.
Blue's average is the higher one, so Blue gets 20 progress points and
Gold gets 20 * 58 / (185/3) = 18.8108....

Challenges: Blue 24, Gold 18.
Overall: Blue 94, Gold 86.8108....
"""

from __future__ import annotations

import json
import unittest
from datetime import date
from pathlib import Path

from break_scoring import (
    Member,
    Session,
    build_competition,
    counts_as_erg,
    counts_for_progress,
    counts_for_team,
    improvement_score,
    is_blocking_duplicate,
    meters_for,
    progress_workout_type,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "data" / "break_competition.json"

WINDOW_START = date(2026, 12, 15)
WINDOW_END = date(2027, 1, 10)
SCORING = {
    "mileage_points": 50,
    "progress_points": 20,
    "challenge_points": 30,
    "improvement_cap": 0.15,
    "recent_sessions": 3,
    "baseline_session_count": 2,
    "pace_weight": 0.7,
    "consistency_weight": 0.3,
    "baseline_flag_seconds_slower_than_2k_split": 40,
    "progress_max_split_seconds": 110,
}
RECOMMENDED = ["4x10", "2x20"]


def _session(rower_id: str, day: date, meters: float, **kwargs) -> Session:
    return Session(rower_id=rower_id, session_date=day, meters=meters, **kwargs)


class RosterConfigTests(unittest.TestCase):
    def test_seed_file_has_47_people_and_balanced_teams(self):
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        roster = data["roster"]
        names = [row["full_name"] for row in roster]
        self.assertEqual(len(names), 47)
        self.assertEqual(len(names), len(set(names)))
        self.assertIn("George Beckwith-Smith", names)
        self.assertIn("Nick Lee", names)
        self.assertIn("Nick Mackool", names)
        self.assertIn("Jack Conley", names)
        self.assertIn("Jack Roach", names)
        by_team: dict[int, list] = {}
        for row in roster:
            by_team.setdefault(row["team"], []).append(row)
        self.assertEqual(sorted(by_team), [1, 2, 3, 4, 5, 6])
        for number in range(1, 6):
            self.assertEqual(len(by_team[number]), 8, number)
        self.assertEqual(len(by_team[6]), 7)
        coxes = [row["full_name"] for row in roster if row["is_coxswain"]]
        self.assertEqual(
            coxes,
            [
                "Jonah McDonnell",
                "Scarlett McGlashan",
                "Nick Lee",
                "Peter DiBella",
                "Shayna Blumenfeld",
            ],
        )
        self.assertIsNone(data["window"]["start"])
        self.assertIsNone(data["window"]["end"])
        self.assertIsNone(data["window"]["log_deadline"])
        self.assertTrue(any(w.get("staple") and w["key"] == "4x10" for w in data["workouts"]))


class ScoringComponentTests(unittest.TestCase):
    def test_improvement_mapping_and_cap(self):
        self.assertAlmostEqual(improvement_score(120, 120, 0.15), 50.0)
        self.assertAlmostEqual(improvement_score(120, 114, 0.15), 50 + (0.05 / 0.15) * 50)
        self.assertAlmostEqual(improvement_score(120, 100, 0.15), 100.0)
        self.assertAlmostEqual(improvement_score(120, 140, 0.15), 0.0)

    def test_rejected_and_other_machines_do_not_count(self):
        self.assertFalse(counts_as_erg(Session("a", WINDOW_START, machine="skierg")))
        self.assertFalse(counts_as_erg(Session("a", WINDOW_START, machine="bikeerg")))
        self.assertFalse(counts_as_erg(Session("a", WINDOW_START, status="rejected")))
        self.assertTrue(counts_as_erg(Session("a", WINDOW_START, status="flagged")))
        self.assertTrue(counts_as_erg(Session("a", WINDOW_START)))

    def test_progress_keeps_threshold_and_drops_steady_or_slow_splits(self):
        threshold = Session(
            "a",
            WINDOW_START,
            meters=11000,
            workout_type="4x10",
            avg_split_seconds=108,
            label="4x10:00/5:00r",
            duration_seconds=2400,
        )
        steady = Session(
            "a",
            WINDOW_START,
            meters=15000,
            avg_split_seconds=108,
            label="15,000m",
            duration_seconds=3240,
        )
        slow = Session(
            "a",
            WINDOW_START,
            meters=11000,
            workout_type="4x10",
            avg_split_seconds=111,
            label="4x10:00/5:00r",
            duration_seconds=2400,
        )
        vo2 = Session(
            "a",
            WINDOW_START,
            meters=9000,
            avg_split_seconds=104,
            label="8x4:00/1:00r",
            duration_seconds=1920,
        )
        self.assertEqual(progress_workout_type(threshold), "4x10")
        self.assertTrue(counts_for_progress(threshold))
        self.assertFalse(counts_for_progress(steady))
        self.assertFalse(counts_for_progress(slow))
        self.assertFalse(counts_for_progress(vo2))
        self.assertEqual(
            progress_workout_type(
                Session("a", WINDOW_START, label="3x20:00/2:00r", avg_split_seconds=109)
            ),
            "3x20",
        )

    def test_duplicate_ignores_rejected_rows(self):
        existing = [
            Session("a", WINDOW_START, meters=5000, workout_type="4x10", status="rejected", session_id="1"),
        ]
        candidate = Session("a", WINDOW_START, meters=5000, workout_type="4x10", session_id="2")
        self.assertFalse(is_blocking_duplicate(existing, candidate))
        existing.append(Session("a", WINDOW_START, meters=5000, workout_type="4x10", session_id="3"))
        self.assertTrue(is_blocking_duplicate(existing, candidate))

    def test_log_deadline_drops_team_meters_only(self):
        member = Member("a", "A", 1)
        session = _session(
            "a",
            date(2027, 1, 10),
            4000,
            workout_type="4x10",
            submitted_on=date(2027, 1, 12),
        )
        self.assertFalse(
            counts_for_team(session, WINDOW_START, WINDOW_END, date(2027, 1, 11))
        )
        self.assertEqual(
            meters_for(
                member,
                [session],
                scope="window",
                window_start=WINDOW_START,
                window_end=WINDOW_END,
                log_deadline=None,
                for_team=False,
            ),
            4000,
        )
        self.assertEqual(
            meters_for(
                member,
                [session],
                scope="window",
                window_start=WINDOW_START,
                window_end=WINDOW_END,
                log_deadline=date(2027, 1, 11),
                for_team=True,
            ),
            0,
        )
        self.assertTrue(counts_for_team(session, WINDOW_START, WINDOW_END, None))

    def test_coxswain_with_meters_joins_the_average(self):
        members = [
            Member("r", "Rower", 1),
            Member("c", "Cox", 1, is_coxswain=True),
        ]
        sessions = [
            _session("r", WINDOW_START, 1000),
            _session("c", WINDOW_START, 1000),
        ]
        result = build_competition(
            members,
            sessions,
            {},
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            log_deadline=None,
            recommended=RECOMMENDED,
            scoring=SCORING,
            today=date(2026, 12, 20),
        )
        team = result["teams"][0]
        self.assertEqual(team["counted_members"], 2)
        self.assertAlmostEqual(team["average_meters"], 1000)

        no_data = build_competition(
            members,
            [_session("r", WINDOW_START, 1000)],
            {},
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            log_deadline=None,
            recommended=RECOMMENDED,
            scoring=SCORING,
            today=date(2026, 12, 20),
        )
        self.assertEqual(no_data["teams"][0]["counted_members"], 1)
        self.assertAlmostEqual(no_data["teams"][0]["total_meters"], 1000)


class WorkedExampleTests(unittest.TestCase):
    def _roster(self) -> tuple[list[Member], list[Session]]:
        members = [Member("blue-cox", "Blue Cox", 1, is_coxswain=True)]
        members.extend(Member(f"blue-{i}", f"Blue {i}", 1) for i in range(1, 7))
        members.append(
            Member(
                "R1",
                "R1",
                1,
                two_k_split_seconds=69,
            )
        )
        members.append(Member("gold-cox", "Gold Cox", 2, is_coxswain=True))
        members.extend(Member(f"gold-{i}", f"Gold {i}", 2) for i in range(1, 6))
        members.append(
            Member("G1", "G1", 2, coach_baselines={"4x10": 106.0})
        )
        self.assertEqual(sum(1 for m in members if m.team_number == 1), 8)
        self.assertEqual(sum(1 for m in members if m.team_number == 2), 7)

        sessions: list[Session] = []
        for member in members:
            if member.member_id in {"R1", "G1", "blue-cox", "gold-cox"}:
                continue
            sessions.append(_session(member.member_id, date(2026, 12, 20), 14000))

        sessions.extend(
            [
                _session(
                    "R1",
                    date(2026, 12, 1),
                    8000,
                    workout_type="4x10",
                    avg_split_seconds=110,
                    session_id="b1",
                ),
                _session(
                    "R1",
                    date(2026, 12, 10),
                    8000,
                    workout_type="4x10",
                    avg_split_seconds=110,
                    session_id="b2",
                ),
                _session(
                    "R1",
                    date(2026, 12, 20),
                    5000,
                    workout_type="4x10",
                    avg_split_seconds=104.5,
                    session_id="w1",
                ),
                _session(
                    "R1",
                    date(2026, 12, 28),
                    5000,
                    workout_type="4x10",
                    avg_split_seconds=104.5,
                    session_id="w2",
                ),
                _session(
                    "R1",
                    date(2027, 1, 5),
                    4000,
                    workout_type="4x10",
                    avg_split_seconds=104.5,
                    session_id="w3",
                ),
                _session(
                    "R1",
                    date(2027, 1, 20),
                    9000,
                    workout_type="4x10",
                    avg_split_seconds=110 * (110 / 120),
                    session_id="after",
                ),
                _session(
                    "R1",
                    date(2026, 12, 22),
                    3000,
                    workout_type="4x10",
                    avg_split_seconds=90,
                    machine="skierg",
                    session_id="ski",
                ),
                _session(
                    "R1",
                    date(2026, 12, 23),
                    2000,
                    workout_type="4x10",
                    avg_split_seconds=90,
                    status="rejected",
                    session_id="rej",
                ),
                _session(
                    "G1",
                    date(2026, 12, 18),
                    10000,
                    workout_type="4x10",
                    avg_split_seconds=109.18,
                    session_id="g-pace",
                ),
                _session(
                    "G1",
                    date(2026, 12, 19),
                    4000,
                    workout_type="2x20",
                    avg_split_seconds=130,
                    session_id="g-cons",
                ),
            ]
        )
        return members, sessions

    def test_seven_versus_eight_and_window_boundaries(self):
        members, sessions = self._roster()
        result = build_competition(
            members,
            sessions,
            {1: 24, 2: 18},
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            log_deadline=None,
            recommended=RECOMMENDED,
            scoring=SCORING,
            today=date(2026, 12, 20),
        )
        by_team = {team["team_number"]: team for team in result["teams"]}
        blue, gold = by_team[1], by_team[2]

        self.assertEqual(blue["roster_size"], 8)
        self.assertEqual(gold["roster_size"], 7)
        self.assertEqual(blue["counted_members"], 7)
        self.assertEqual(gold["counted_members"], 6)
        self.assertAlmostEqual(blue["total_meters"], 98000)
        self.assertAlmostEqual(gold["total_meters"], 84000)
        self.assertAlmostEqual(blue["average_meters"], 14000)
        self.assertAlmostEqual(gold["average_meters"], 14000)
        self.assertAlmostEqual(blue["mileage_points"], 50)
        self.assertAlmostEqual(gold["mileage_points"], 50)

        r1 = next(row for row in result["individuals"] if row["member"].member_id == "R1")
        self.assertAlmostEqual(r1["team_meters"], 14000)
        self.assertAlmostEqual(r1["window_meters"], 14000)
        self.assertAlmostEqual(r1["all_time_meters"], 39000)
        self.assertEqual(r1["window_workouts"], 3)
        self.assertEqual(r1["all_time_workouts"], 6)
        self.assertAlmostEqual(r1["window_progress"]["score"], 185 / 3)
        self.assertTrue(r1["window_progress"]["soft_baselines"])
        self.assertAlmostEqual(r1["all_time_progress"]["score"], 64.259259, places=4)

        g1 = next(row for row in result["individuals"] if row["member"].member_id == "G1")
        self.assertAlmostEqual(g1["window_progress"]["score"], 58)
        self.assertEqual(g1["window_progress"]["types_completed"], 2)

        self.assertAlmostEqual(blue["progress_average"], 185 / 3)
        self.assertAlmostEqual(gold["progress_average"], 58)
        self.assertEqual(blue["progress_members"], 1)
        self.assertAlmostEqual(blue["progress_points"], 20)
        self.assertAlmostEqual(gold["progress_points"], 20 * 58 / (185 / 3))
        self.assertAlmostEqual(blue["challenge_points"], 24)
        self.assertAlmostEqual(gold["challenge_points"], 18)
        self.assertAlmostEqual(blue["overall"], 94)
        self.assertAlmostEqual(gold["overall"], 50 + (20 * 58 / (185 / 3)) + 18)

        self.assertEqual(result["phase"], "during")
        self.assertIn("Dec 15", result["label"])
        self.assertIn("Jan 10", result["label"])

        before = build_competition(
            members,
            sessions,
            {1: 24, 2: 18},
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            log_deadline=None,
            recommended=RECOMMENDED,
            scoring=SCORING,
            today=date(2026, 12, 1),
        )
        self.assertEqual(before["phase"], "before")
        self.assertTrue(before["label"].startswith("Competition starts"))

        after = build_competition(
            members,
            sessions,
            {1: 24, 2: 18},
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            log_deadline=None,
            recommended=RECOMMENDED,
            scoring=SCORING,
            today=date(2027, 1, 11),
        )
        self.assertEqual(after["phase"], "after")
        self.assertTrue(after["label"].startswith("Final"))
        after_blue = next(team for team in after["teams"] if team["team_number"] == 1)
        self.assertAlmostEqual(after_blue["total_meters"], 98000)


if __name__ == "__main__":
    unittest.main()
