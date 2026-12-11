"""PM5 screen reading: summary row, piece title, and streak dates."""

from __future__ import annotations

import unittest
from datetime import date

from scripts.ocr_processor import extract_distance, extract_split, parse_pm5_screen
from scripts.pacing import streak_from_dates

STEADY_15K = """
(Iconcept 2.
PM5
View Detail
15,000m
Dec 09 2026
time meter
/500m
³/m
58:35.5 15000 1:57.1 21
11:49.6
3000
1:58.2
22
11:45.0
6000
1:57.5
22
11:40.8
9000
1:56.8
21
11:42.0 12000 1:57.0 21
11:38.1 15000 1:56.3 21
"""

THIRTY_MIN = """
Oconcept 2®
View Detail
1x30:00/1:30r
Total Time:
Dec 08 2026
31:30.0
time meter 1500m % ¥
30:00.0
7825
1:55.0 22
30:00.0
7826
1:55.0 22
r1094
"""

FOUR_BY_TEN = """
Clconcept 2.
PM5
View Detail
4x10:00/5:00г
Total Time:
Dec 08 2026
1:00:00.0
time meter 500m
40:00.0
11596
1:43.4
25
10:00.0
2836
1:45,7
22
10:00.0
2866
1:44.6 24
10:00.0
2916
1:42.8 26
10:00.0
2978
1:40.7 29
r657
"""


class Pm5ParseTests(unittest.TestCase):
    def test_fifteen_k_uses_summary_not_the_chart_default(self):
        reading = parse_pm5_screen(STEADY_15K)
        self.assertEqual(reading["distance_meters"], 15000)
        self.assertEqual(reading["split_seconds"], 117.1)
        self.assertEqual(reading["duration_seconds"], 3516)
        self.assertEqual(reading["piece_label"], "15,000m")
        self.assertEqual(reading["workout_key"], "")
        self.assertEqual(extract_distance(STEADY_15K), 15000)
        self.assertEqual(extract_split(STEADY_15K), 117.1)

    def test_thirty_minutes_ignores_pace_column_read_as_1500m(self):
        reading = parse_pm5_screen(THIRTY_MIN)
        self.assertEqual(reading["distance_meters"], 7826)
        self.assertEqual(reading["split_seconds"], 115.0)
        self.assertEqual(reading["duration_seconds"], 1800)
        self.assertEqual(reading["piece_label"], "30:00")
        self.assertEqual(reading["workout_key"], "30:00")

    def test_four_by_ten_uses_total_row_not_an_interval_or_500m(self):
        reading = parse_pm5_screen(FOUR_BY_TEN)
        self.assertEqual(reading["distance_meters"], 11596)
        self.assertEqual(reading["split_seconds"], 103.4)
        self.assertEqual(reading["duration_seconds"], 2400)
        self.assertEqual(reading["piece_label"], "4x10:00/5:00r")
        self.assertEqual(reading["workout_key"], "4x10")

    def test_ten_by_five_hundred_still_maps_to_the_chart(self):
        text = """
        10x500m
        time meter /500m
        18:20.0
        5000
        1:50.0
        22
        1:32.0
        500
        1:49.0
        """
        reading = parse_pm5_screen(text)
        self.assertEqual(reading["distance_meters"], 5000)
        self.assertEqual(reading["split_seconds"], 110.0)
        self.assertEqual(reading["workout_key"], "ten_x_500")
        self.assertEqual(reading["piece_label"], "10x500")


class OtherScreenTests(unittest.TestCase):
    def test_short_piece_uses_the_pace_after_the_meters(self):
        text = """
        Aconcept 2
        PM5
        View Detail
        1x1000m/2:30r
        Total Time:
        Nov 28 2026
        5:49.7
        time meter /500m
        3:19.7
        1000
        1:39.8 29
        r314
        """
        reading = parse_pm5_screen(text)
        self.assertEqual(reading["distance_meters"], 1000)
        self.assertEqual(reading["split_seconds"], 99.8)
        self.assertEqual(reading["duration_seconds"], 200)
        self.assertEqual(reading["piece_label"], "1x1000")

    def test_heart_rate_screen_is_not_a_piece(self):
        text = """
        WEIGHTLIFTING
        Today 7:35 AM to 8:15 AM
        ZONE 5 189+ BPM 0%
        DURATION 0:40:04
        """
        reading = parse_pm5_screen(text)
        self.assertIsNone(reading["split_seconds"])
        self.assertIsNone(reading["distance_meters"])
        self.assertEqual(reading["workout_key"], "")


class StreakDateTests(unittest.TestCase):
    def test_daily_pieces_count_and_a_two_day_gap_continues(self):
        count, last = streak_from_dates(
            [date(2026, 12, 8), date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)]
        )
        self.assertEqual(count, 3)
        self.assertEqual(last, date(2026, 12, 10))

        continued, _last = streak_from_dates([date(2026, 12, 8), date(2026, 12, 10)])
        self.assertEqual(continued, 2)

    def test_three_day_gap_starts_over(self):
        count, last = streak_from_dates([date(2026, 12, 1), date(2026, 12, 5), date(2026, 12, 6)])
        self.assertEqual(count, 2)
        self.assertEqual(last, date(2026, 12, 6))

    def test_no_workouts_is_zero(self):
        self.assertEqual(streak_from_dates([]), (0, None))


if __name__ == "__main__":
    unittest.main()
