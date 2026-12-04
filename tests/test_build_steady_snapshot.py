import unittest

try:
    import numpy  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest("the snapshot builder requires NumPy")

from build_steady_snapshot import last_month_end


class MonthEndTests(unittest.TestCase):
    def test_a_month_closes_on_its_last_calendar_day_or_at_the_next_session(self):
        october_end = ["2026-10-29", "2026-10-30", "2026-11-02"]
        self.assertEqual(last_month_end(october_end), 1)
        # 2026-11-27 is a Friday: 2026-11-30 may still trade, so November is not closed yet.
        self.assertEqual(last_month_end([*october_end, "2026-11-27"]), 1)
        # No session can follow 2026-11-30 in November.
        self.assertEqual(last_month_end([*october_end, "2026-11-27", "2026-11-30"]), 4)
        self.assertEqual(last_month_end([*october_end, "2026-11-30", "2026-12-01"]), 3)
        self.assertEqual(last_month_end(["2026-12-30", "2026-12-31"]), 1)


if __name__ == "__main__":
    unittest.main()
