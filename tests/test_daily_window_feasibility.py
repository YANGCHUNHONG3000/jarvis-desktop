import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from agent_service.daily_window_feasibility import Candidate, evaluate


FOURTEEN = Candidate(
    opens_at="2026-04-10T09:00-04:00",
    closes_at="2026-04-10T17:00-04:00",
    last_entry="2026-04-10T16:55-04:00",
    available_from="2026-04-10T16:46-04:00",
    available_until="2026-04-10T17:06-04:00",
)


class WindowFeasibilityTests(unittest.TestCase):
    def test_fourteen_minutes_cannot_fit_twenty(self):
        result = evaluate(FOURTEEN, timedelta(minutes=20))

        self.assertEqual(result.status, "infeasible")
        self.assertEqual(result.shared_time, timedelta(minutes=14))
        self.assertIsNone(result.entry_range_utc)
        self.assertIn("0:14:00", result.reason)
        self.assertIn("0:20:00", result.reason)

    def test_opening_time_leaves_only_fourteen_minutes(self):
        candidate = Candidate(
            opens_at="2026-06-12T10:00-04:00",
            closes_at="2026-06-12T17:00-04:00",
            last_entry="2026-06-12T16:30-04:00",
            available_from="2026-06-12T09:42-04:00",
            available_until="2026-06-12T10:14-04:00",
        )

        result = evaluate(candidate, timedelta(minutes=20))

        self.assertEqual(result.status, "infeasible")
        self.assertEqual(result.shared_time, timedelta(minutes=14))
        self.assertIsNone(result.entry_range_utc)
        self.assertIn("0:14:00", result.reason)
        self.assertIn("0:20:00", result.reason)

        exact_fit = evaluate(candidate, timedelta(minutes=14))
        opening_utc = datetime(2026, 6, 12, 14, 0, tzinfo=timezone.utc)
        self.assertEqual(exact_fit.status, "feasible")
        self.assertEqual(exact_fit.entry_range_utc, (opening_utc, opening_utc))

    def test_overnight_with_half_hour_offset_and_utc_availability(self):
        candidate = Candidate(
            opens_at="2026-04-10T23:40+05:30",
            closes_at="2026-04-11T00:40+05:30",
            last_entry="2026-04-11T00:15+05:30",
            available_from="2026-04-10T18:20Z",
            available_until="2026-04-10T18:50Z",
        )
        result = evaluate(candidate, timedelta(minutes=20))

        self.assertEqual(result.status, "feasible")
        self.assertEqual(result.shared_time, timedelta(minutes=30))
        self.assertEqual(result.source, candidate)
        earliest, latest = result.entry_range_utc
        self.assertEqual(earliest.isoformat(), "2026-04-10T18:20:00+00:00")
        self.assertEqual(latest.isoformat(), "2026-04-10T18:30:00+00:00")

    def test_exact_cutoff_and_closing_are_allowed(self):
        candidate = replace(FOURTEEN, last_entry=FOURTEEN.available_from)
        result = evaluate(candidate, timedelta(minutes=14))

        self.assertEqual(result.status, "feasible")
        entry = datetime(2026, 4, 10, 20, 46, tzinfo=timezone.utc)
        self.assertEqual(result.entry_range_utc, (entry, entry))

    def test_cutoff_can_limit_entry_even_when_overlap_is_long_enough(self):
        for cutoff, expected in (("16:48", "feasible"), ("16:45", "infeasible")):
            with self.subTest(cutoff=cutoff):
                candidate = replace(FOURTEEN, last_entry=f"2026-04-10T{cutoff}-04:00")
                result = evaluate(candidate, timedelta(minutes=10))

                self.assertEqual(result.status, expected)
                self.assertEqual(result.shared_time, timedelta(minutes=14))
                if expected == "feasible":
                    self.assertEqual(
                        tuple(bound.isoformat() for bound in result.entry_range_utc),
                        ("2026-04-10T20:46:00+00:00", "2026-04-10T20:48:00+00:00"),
                    )
                else:
                    self.assertIsNone(result.entry_range_utc)
                    self.assertIn("last entry", result.reason)

    def test_touching_intervals_have_no_positive_overlap(self):
        candidate = replace(FOURTEEN, available_from=FOURTEEN.closes_at)
        result = evaluate(candidate, timedelta(microseconds=1))

        self.assertEqual(result.status, "infeasible")
        self.assertEqual(result.shared_time, timedelta(0))
        self.assertIsNone(result.entry_range_utc)
        self.assertIn("no positive overlap", result.reason)

    def test_repeated_wall_clock_time_is_distinct_with_explicit_offsets(self):
        candidate = Candidate(
            opens_at="2026-11-01T01:30-04:00",
            closes_at="2026-11-01T01:30-05:00",
            last_entry="2026-11-01T01:45-04:00",
            available_from="2026-11-01T05:30Z",
            available_until="2026-11-01T06:30Z",
        )
        result = evaluate(candidate, timedelta(hours=1))

        self.assertEqual(result.status, "feasible")
        self.assertEqual(result.shared_time, timedelta(hours=1))
        entry = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
        self.assertEqual(result.entry_range_utc, (entry, entry))

    def test_missing_or_invalid_timestamps_are_undetermined(self):
        for field, value in (
            ("last_entry", None),
            ("last_entry", "2026-04-10T16:55"),
            ("last_entry", "2026-04-10T16:55-00:00"),
            ("last_entry", "16:55-04:00"),
            ("last_entry", "2026-04-31T16:55-04:00"),
            ("closes_at", "2026-04-10T01:00-04:00"),
            ("available_until", FOURTEEN.opens_at),
        ):
            with self.subTest(field=field, value=value):
                candidate = replace(FOURTEEN, **{field: value})
                result = evaluate(candidate, timedelta(minutes=20))

                self.assertEqual(result.status, "undetermined")
                self.assertIsNone(result.shared_time)
                self.assertIsNone(result.entry_range_utc)
                self.assertIn(field, result.reason)

    def test_nonpositive_stays_are_undetermined(self):
        for duration in (timedelta(0), timedelta(minutes=-1)):
            with self.subTest(duration=duration):
                result = evaluate(FOURTEEN, duration)

                self.assertEqual(result.status, "undetermined")
                self.assertIsNone(result.entry_range_utc)
                self.assertIn("positive", result.reason)
